// Build Job : https://cicd.zopen.community/view/Framework/job/Port-Build/
// This build job will build a https://github.com/zopencommunity/meta compatible project and archive the pax.Z artifact
// This job is configured to clone the meta repo at the outset into the current working directory.
// This job must run on the z/OS zot system
// Inputs: 
//   - PORT_GITHUB_REPO : e.g: https://github.com/zopencommunity/makeport.git
//   - PORT_BRANCH : (default: main)
//   - PORT_SOURCE_URL : optional alternate source URL passed through to zopen-build as ZOPEN_SOURCE_URL
//   - BUILD_LINE: dev or stable
//   - FORCE_CLANG : Build using clang
//   - GENERATE_PAX_RPM : (default: true) Generate pax and RPM packages. Set to false to skip -gr -sp options
//   - PUBLISH_PYTHON_WHEEL : Stage Python wheels produced by zopen-build for publication
//   - NODE_LABEL: Label of the Jenkins node to run on (default: zos)
//   - META_GITHUB_REPO : optional meta repository URL override
//   - META_BRANCH : optional meta branch override (defaults to the SCM branch)
// Output:
//   - pax.Z artifact is published as a Jenkins artifact
//   - Python wheels are staged under wheels/ when PUBLISH_PYTHON_WHEEL is true
//   - package is copied to /jenkins/build on z/OS zot system

def port_github_repo = params.PORT_GITHUB_REPO ?: ""
def port_branch      = params.PORT_BRANCH      ?: "main"
def port_source_url  = params.PORT_SOURCE_URL  ?: ""
def build_line       = params.BUILD_LINE       ?: ""
def force_clang      = params.FORCE_CLANG != null ? params.FORCE_CLANG : false
def generate_pax_rpm = params.GENERATE_PAX_RPM != null ? params.GENERATE_PAX_RPM : true
def publish_python_wheel = params.PUBLISH_PYTHON_WHEEL != null ? params.PUBLISH_PYTHON_WHEEL : false
def skip_test        = params.SKIP_TEST != null ? params.SKIP_TEST : false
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

    // Use the SCM repository and branch for the meta checkout by default. This
    // lets a job whose build.groovy comes from a fork or feature branch test the
    // matching meta changes without requiring them to be merged upstream first.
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

    def paxRpmOptions = "-gp -sp -gr -sr"
    if (!generate_pax_rpm) {
      paxRpmOptions = ""
    }

    def testOption = skip_test ? "-sc" : ""

    cleanWorkspace()

    def gpgBindings = [
      file(credentialsId: 'ZOPEN_GPG_PUBLIC_KEY_FILE', variable: 'ZOPEN_GPG_PUBLIC_KEY_FILE'),
      file(credentialsId: 'ZOPEN_GPG_SECRET_KEY_FILE', variable: 'ZOPEN_GPG_SECRET_KEY_FILE'),
      file(credentialsId: 'ZOPEN_GPG_SECRET_KEY_PASSPHRASE_FILE', variable: 'ZOPEN_GPG_SECRET_KEY_PASSPHRASE_FILE')
    ]

    try {
      withCredentials(gpgBindings) {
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
          "PAX_RPM_OPTIONS=${paxRpmOptions}",
          "PUBLISH_PYTHON_WHEEL=${publish_python_wheel}",
          "TEST_OPTION=${testOption}"
        ]) {
          sh '''bash -e -s << \'BASH\'
            set +e
            . /jenkins/.env
            set -e
            export NO_COLOR=1
            export ZOPEN_IS_BOT=1
            export GIT_UTF8_CCSID=819

            # Every build gets its own zopen rootfs inside the workspace, so
            # zopen-build cannot leave the port or its dependencies in the
            # node's shared zopen installation.
            build_rootfs="${WORKSPACE}/.zopen"

            export TMPDIR="${WORKSPACE}/tmp"
            mkdir -p "$TMPDIR"

            git init
            git remote add origin "${META_GITHUB_REPO}"
            git fetch --tags --force --depth=1 origin "${META_BRANCH}:refs/remotes/origin/${META_BRANCH}"
            git checkout -f "origin/${META_BRANCH}"

            export PATH="${WORKSPACE}/bin:$PATH"

            # Create a minimal environment with the workspace copy of
            # zopen-init, so PR changes to the initialisation logic are exercised
            # too. --no-bootstrap reuses the tools already provided by
            # /jenkins/.env instead of installing them again. No settings are
            # inherited from the node's zopen configuration: the release line
            # follows the Jenkins BUILD_LINE parameter and everything else uses
            # zopen-init defaults.
            zopen_init_args="--yes --no-bootstrap --noenable-stats --bypass-prereq-checks --bypass-size-checks"
            case "${BUILD_LINE}" in
              [Dd][Ee][Vv]) zopen_init_args="${zopen_init_args} --releaseline-dev" ;;
            esac
            # zopen-init gives ZOPEN_ROOT_PATH precedence over its positional
            # rootfs argument. Override any inherited value so initialization
            # cannot be redirected into the node's shared installation.
            export ZOPEN_ROOT_PATH="${build_rootfs}"
            "${WORKSPACE}/bin/zopen-init" ${zopen_init_args} "${build_rootfs}"
            unset ZOPEN_ROOT_PATH
            . "${build_rootfs}/etc/zopen-config"

            # Sourcing the generated config can reorder PATH; keep the PR's
            # zopen tooling ahead of the node's installed copy.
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
            zopen-build -v -b release -u ${TEST_OPTION} ${PAX_RPM_OPTIONS} --no-set-active ${EXTRA_OPTIONS}

            # zopen-build copies the port's own wheels to install/dist. Name that
            # directory exactly rather than searching for *.whl: an unanchored
            # search also picks up wheels shipped as package data under
            # lib/python, which would then be published to the zopen index as if
            # they were the port's output.
            #
            # A shell glob, not find -path. z/OS find has no -path operator at
            # all -- it fails with FSUM6372 -- so with 2>/dev/null the search
            # quietly matched nothing and the build reported "produced no wheel"
            # for a wheel that had just been built. That went unnoticed because
            # it depends on the node: it works only where zopen's findutils
            # precedes /bin on PATH, which is true of some build agents and not
            # others. Globbing one directory needs no external command, so it
            # behaves the same everywhere -- and since every wheel lands in that
            # single directory, same-named wheels cannot collide the way they
            # could when several subtrees were flattened into one.
            if [ "${PUBLISH_PYTHON_WHEEL}" = "true" ]; then
              mkdir -p "${WORKSPACE}/wheels"
              wheel_count=0
              for wheel in install/dist/*.whl; do
                [ -f "$wheel" ] || continue
                cp "$wheel" "${WORKSPACE}/wheels/" || exit 1
                wheel_count=$((wheel_count + 1))
              done

              if [ "$wheel_count" -eq 0 ]; then
                echo "ERROR: PUBLISH_PYTHON_WHEEL is enabled, but zopen-build produced no wheel under install/dist/." >&2
                exit 1
              fi
              echo "Staged ${wheel_count} Python wheel(s) for publication."
            fi

            # Clean TMPDIR and restore permissions on test directories
            chmod -Rfh u+rwx "${TMPDIR}" 2>/dev/null || true
            rm -rf "${TMPDIR}" 2>/dev/null || true

            # Copy built RPMs to workspace for archiving
            if [ -d "rpmbuild/RPMS" ] && [ "$(ls -A "rpmbuild/RPMS" 2>/dev/null)" ]; then
              mkdir -p "${WORKSPACE}/rpms"
              cp -R "rpmbuild/RPMS/"* "${WORKSPACE}/rpms/" 2>/dev/null || true
            fi
BASH'''
        }
      }
    } finally {
      try {
        archiveArtifacts artifacts: '**/install/*.pax.Z,**/install/*.pax.Z.asc,rpms/**/*.rpm,wheels/**/*.whl,**/install/metadata.json,**/*_config.log,**/*_build.log,**/*_check.log,**/*_install.log, **/test.status, **/install/.builddeps, **/install/.version, **/install/.runtimedeps',
                         excludes: '.zopen/**',
                         allowEmptyArchive: true,
                         fingerprint: true
      } finally {
        cleanWorkspace()
      }
    }
  }
}
