// RPM Build Job
// Runs zopen-rpmbuild against a spec file from a given GitHub project repo.
// meta.git is shallow cloned (depth=1) by the SCM configuration.
// This job must run on the z/OS zot system.
//
// Inputs:
//   PROJECT_GITHUB_REPO   : GitHub repo containing build.spec (e.g. https://github.com/zopencommunity/myport.git)
//   PROJECT_BRANCH        : Branch to checkout (default: main)
//   SPEC_FILE             : Path to spec file relative to project root (default: build.spec)
//   SOURCE_DIR            : Optional directory containing source files (relative to project root).
//                           If empty, automatically uses 'SOURCES' directory if it exists.
//                           Set to a non-empty directory name to use a custom source directory (e.g. rpm-sources).
//                           Leave empty for virtual/meta packages with no sources
//   BUILD_BINARY          : Boolean - build binary RPM only, skip source RPM (default: true)
//   SIGN_RPM              : Boolean - GPG-sign generated RPMs after build (default: true)
//   BUILDROOT             : RPM build root directory (default: ~/rpmbuild)
//   NODE_LABEL            : Label of the node to run on (default: zos)
//   GPG_KEY_CREDENTIAL    : Credential ID for GPG secret key file (default: ZOPEN_GPG_SECRET_KEY_FILE)
//   GPG_PASS_CREDENTIAL   : Credential ID for GPG passphrase file (default: ZOPEN_GPG_SECRET_KEY_PASSPHRASE_FILE)

def node_label     = params.NODE_LABEL           ?: "zos"
def project_repo   = params.PROJECT_GITHUB_REPO  ?: ""
def project_branch = params.PROJECT_BRANCH       ?: "main"
def spec_file      = params.SPEC_FILE            ?: "build.spec"
def source_dir     = params.SOURCE_DIR           ?: ""
def buildroot      = params.BUILDROOT            ?: ""
def build_binary   = params.BUILD_BINARY != null ? params.BUILD_BINARY : true
def sign_rpm       = params.SIGN_RPM != null     ? params.SIGN_RPM     : true
def gpg_key_cred   = params.GPG_KEY_CREDENTIAL   ?: "ZOPEN_GPG_SECRET_KEY_FILE"
def gpg_pass_cred  = params.GPG_PASS_CREDENTIAL  ?: "ZOPEN_GPG_SECRET_KEY_PASSPHRASE_FILE"

node(node_label) {

  deleteDir()
  def ws = env.WORKSPACE

  try {
  stage('Build RPM') {
    if (!project_repo) {
      error "PROJECT_GITHUB_REPO is required"
    }

    def project_name = project_repo.tokenize('/').last().replaceAll('\\.git$', '')

    // Set default buildroot as the cloned project repository directory inside the workspace
    def localBuildroot = buildroot ?: "${ws}/${project_name}/rpmbuild"

    // Construct the zopen-rpmbuild command options (base command)
    def cmdOptions = "\"${spec_file}\" --buildroot \"${localBuildroot}\""
    if (build_binary) {
      cmdOptions += " --build-binary"
    }

    // Run everything in a single, robust bash execution
    deleteDir()
    checkout scm

    // Construct sign flag for command execution
    if (sign_rpm) {
      cmdOptions += " --sign"
    }

    // Set up dynamic credentials mapping based on sign_rpm parameter
    def gpgBindings = sign_rpm ? [
      file(credentialsId: gpg_key_cred,  variable: 'ZOPEN_GPG_SECRET_KEY_FILE'),
      file(credentialsId: gpg_pass_cred, variable: 'ZOPEN_GPG_SECRET_KEY_PASSPHRASE_FILE')
    ] : []

    // Define the build commands closure
    def runBuild = {
      withEnv([
        "PROJECT_REPO=${project_repo}",
        "PROJECT_BRANCH=${project_branch}",
        "PROJECT_NAME=${project_name}",
        "SPEC_FILE=${spec_file}",
        "SOURCE_DIR=${source_dir}",
        "LOCAL_BUILDROOT=${localBuildroot}",
        "CMD_OPTIONS=${cmdOptions}"
      ]) {
        sh '''bash -e -s << \'BASH\'
          export _BPXK_AUTOCVT=ON
          set +e
          . /jenkins/.env
          set -e

          export PATH="${WORKSPACE}/bin:$PATH"
          export NO_COLOR=1
          export ZOPEN_IS_BOT=1
          export TMPDIR="${WORKSPACE}/tmp"
          export GPG_TTY="/dev/null"
          mkdir -p "$TMPDIR"

          # 1. Print version diagnostics
          zopen-rpmbuild --version || true

          # 2. Clone repo clean
          rm -rf "${PROJECT_NAME}"
          git clone -b "${PROJECT_BRANCH}" "${PROJECT_REPO}" "${PROJECT_NAME}"

          # 3. Verify spec file exists
          if [ ! -f "${PROJECT_NAME}/${SPEC_FILE}" ]; then
            echo "ERROR: Spec file not found in repository: ${PROJECT_NAME}/${SPEC_FILE}" >&2
            exit 1
          fi

          # 4. Determine source directory (default to 'SOURCES' if it exists)
          EFFECTIVE_SOURCE_DIR="${SOURCE_DIR}"
          if [ -z "${EFFECTIVE_SOURCE_DIR}" ]; then
            if [ -d "${PROJECT_NAME}/SOURCES" ]; then
              EFFECTIVE_SOURCE_DIR="SOURCES"
              echo "INFO: Found default 'SOURCES' directory, will use it automatically"
            fi
          fi

          # 5. Build command with source-dir if applicable
          BUILD_CMD="zopen-rpmbuild ${CMD_OPTIONS}"
          if [ -n "${EFFECTIVE_SOURCE_DIR}" ]; then
            BUILD_CMD="${BUILD_CMD} --source-dir \"${EFFECTIVE_SOURCE_DIR}\""
          fi

          # 6. Build
          cd "${PROJECT_NAME}"
          eval "${BUILD_CMD}"

          # 5. Copy binary and source RPMs to workspace for archiving
          mkdir -p "${WORKSPACE}/rpms"
          cp -R "${LOCAL_BUILDROOT}/RPMS/"* "${WORKSPACE}/rpms/" 2>/dev/null || true
          cp -R "${LOCAL_BUILDROOT}/SRPMS/"* "${WORKSPACE}/rpms/" 2>/dev/null || true
BASH'''
      }
    }

    if (sign_rpm) {
      withCredentials(gpgBindings) {
        runBuild()
      }
    } else {
      runBuild()
    }

    archiveArtifacts artifacts: "rpms/**/*.rpm",
                     allowEmptyArchive: false,
                     fingerprint: true
  }
  } finally {
    deleteDir()
  }

}
