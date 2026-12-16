// PR Build/Test Job
// Builds and tests a https://github.com/zopencommunity/meta compatible project
// without requiring credentials or generating pax/RPM packages.
// This job is configured to clone the meta repo at the outset into the current working directory.
// This job must run on the z/OS zot system
// Inputs: 
//   - PORT_GITHUB_REPO : e.g: https://github.com/zopencommunity/makeport.git
//   - PORT_BRANCH : (default: main)
//   - PORT_SOURCE_URL : optional alternate source URL passed through to zopen-build as ZOPEN_SOURCE_URL
//   - BUILD_LINE: dev or stable
//   - BUILD_BRANCH : optional zopen-build branch override passed through as ZOPEN_GIT_BRANCH
//   - FORCE_CLANG : Build using clang
//   - NODE_LABEL: Label of the node to run on (default: zos)
//   - node : alias for NODE_LABEL; used when this job is started by the pipeline
//   - META_GITHUB_REPO : optional meta repository URL override
//   - META_BRANCH : optional meta branch override (defaults to the SCM branch)
// Output:
//   - Build/test logs and test.status are archived

def port_github_repo = params.PORT_GITHUB_REPO ?: ""
def port_branch      = params.PORT_BRANCH      ?: "main"
def port_source_url  = params.PORT_SOURCE_URL  ?: ""
def build_line       = params.BUILD_LINE       ?: ""
def force_clang      = params.FORCE_CLANG != null ? params.FORCE_CLANG : false
def node_label       = params.node ?: (params.NODE_LABEL ?: "zos")

node(node_label) {
  def cleanWorkspace = {
    sh '''bash -s << \'BASH\'
      set +e
      chmod -Rfh u+rwx . 2>/dev/null || true
      rm -rf * .[!.]* 2>/dev/null || true
BASH'''
    deleteDir()
  }

  cleanWorkspace()

  stage('Build Project') {
    if (!port_github_repo) {
      error "PORT_GITHUB_REPO is required"
    }
    def port_name = port_github_repo.tokenize('/').last().replaceAll('\\.git$', '')

    // Determine SCM branch fallback dynamically from the SCM definition
    def scmBranch = "main"
    if (scm && scm.branches && scm.branches.size() > 0) {
      scmBranch = scm.branches[0].name.replaceAll('\\*\\/', '').replaceAll('refs/heads/', '').replaceAll('origin/', '')
    }

    // Test the meta version matching this pipeline's SCM repo and branch.
    def metaRepo = params.META_GITHUB_REPO ?: "https://github.com/zopencommunity/meta.git"
    if (!params.META_GITHUB_REPO && scm && scm.getUserRemoteConfigs()) {
      def scmUrl = scm.getUserRemoteConfigs()[0]?.getUrl()
      if (scmUrl) {
        metaRepo = scmUrl
      }
    }
    def metaBranch = params.META_BRANCH ?: scmBranch

    // Determine build options
    def extraOptions = ""
    if (force_clang) {
      extraOptions += " --comp clang"
    }
    if (build_line) {
      extraOptions += " --build ${build_line}"
    }


    boolean aborted = false
    try {
      withEnv([
          "PORT_NAME=${port_name}",
          "PORT_BRANCH=${port_branch}",
          "PORT_GITHUB_REPO=${port_github_repo}",
          "BUILD_BRANCH=${params.BUILD_BRANCH ?: ''}",
          "BUILD_LINE=${build_line}",
          "META_BRANCH=${metaBranch}",
          "META_GITHUB_REPO=${metaRepo}",
          "PORT_SOURCE_URL=${port_source_url}",
          "EXTRA_OPTIONS=${extraOptions}",
      ]) {
        sh '''bash -e -s << \'BASH\'
            export _BPXK_AUTOCVT=ON
            set +e
            . /jenkins/.env
            set -e

            export NO_COLOR=1
            export ZOPEN_IS_BOT=1

            # Run the build in its own process group so an abort terminates the
            # whole process tree instead of letting Jenkins force-kill the build.
            set -m
            run_build() {
            # Keep the build's zopen rootfs inside the workspace.
            build_rootfs="${WORKSPACE}/.zopen"

            export TMPDIR="${WORKSPACE}/tmp"
            mkdir -p "$TMPDIR"

            git init
            git remote add origin "${META_GITHUB_REPO}"
            git fetch --tags --force --depth=1 origin "${META_BRANCH}:refs/remotes/origin/${META_BRANCH}"
            git checkout -f "origin/${META_BRANCH}"

            export PATH="${WORKSPACE}/bin:$PATH"

            # Create a minimal workspace rootfs with the checked-out zopen-init.
            zopen_init_args="--yes --minimal"
            case "${BUILD_LINE}" in
              [Dd][Ee][Vv]) zopen_init_args="${zopen_init_args} --releaseline-dev" ;;
            esac
            # Prevent an inherited ZOPEN_ROOT_PATH from overriding the workspace rootfs.
            export ZOPEN_ROOT_PATH="${build_rootfs}"
            "${WORKSPACE}/bin/zopen-init" ${zopen_init_args} "${build_rootfs}"
            unset ZOPEN_ROOT_PATH
            . "${build_rootfs}/etc/zopen-config"

            # Keep workspace tooling first.
            export PATH="${WORKSPACE}/bin:$PATH"

            if [ ! -z "${BUILD_BRANCH}" ]; then
              export ZOPEN_GIT_BRANCH="${BUILD_BRANCH}"
            fi
            if [ ! -z "${PORT_SOURCE_URL}" ]; then
              export ZOPEN_SOURCE_URL="${PORT_SOURCE_URL}"
            fi


            # Clone and build
            git clone -b "${PORT_BRANCH}" "${PORT_GITHUB_REPO}" "${PORT_NAME}"
            cd "${PORT_NAME}"

            # Run build using the workspace version of zopen-build to test PR changes
            zopen-build -v -b release -u --no-set-active ${EXTRA_OPTIONS}


            # Remove TMPDIR unless it points at the workspace root.
            if [ -n "${TMPDIR}" ] && [ "${TMPDIR}" != "${WORKSPACE}" ]; then
              chmod -Rfh u+rwx "${TMPDIR}" 2>/dev/null || true
              rm -rf "${TMPDIR}" 2>/dev/null || true
            fi
            }

            run_build &
            build_pid=$!
            trap '
              /bin/echo "Abort received; terminating build process group ${build_pid}"
              /bin/kill -s TERM -- -"${build_pid}" 2>/dev/null || true
              /bin/sleep 5
              /bin/kill -s KILL -- -"${build_pid}" 2>/dev/null || true
            ' TERM INT HUP
            wait "${build_pid}"
BASH'''
      }
    } catch (org.jenkinsci.plugins.workflow.steps.FlowInterruptedException e) {
      aborted = true
      currentBuild.result = 'ABORTED'
      throw e
    } finally {
      try {
        if (!aborted) {
          archiveArtifacts artifacts: '**/*_config.log,**/*_build.log,**/*_check.log,**/*_install.log, **/test.status',
                           excludes: '.zopen/**',
                           allowEmptyArchive: true,
                           fingerprint: true
        }
      } finally {
        cleanWorkspace()
      }
    }
  }
}
