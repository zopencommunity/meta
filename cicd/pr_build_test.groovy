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


    // Outside the workspace so cleanWorkspace() cannot remove it first.
    def pgidFile = "${pwd(tmp: true)}/pr_build_test.pgid"

    boolean aborted = false
    try {
      withEnv([
          "PGID_FILE=${pgidFile}",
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

            # Parse the rest of the script before running it: bash reads this
            # script from stdin, and background jobs can move the shared input
            # offset so later lines would be re-read or garbled.
            {
              # Set the trap before starting the build so an early abort is not
              # missed; exit so the build is never started after an abort.
              build_pid=
              trap '
                if [ -n "${build_pid}" ]; then
                  /bin/echo "Abort received; terminating build process group ${build_pid}"
                  kill -s TERM -- "-${build_pid}" 2>/dev/null || true
                  /bin/sleep 5
                  kill -s KILL -- "-${build_pid}" 2>/dev/null || true
                else
                  /bin/echo "Abort received before the build started"
                fi
                exit 143
              ' TERM INT HUP
              # Send TERM to process group $1, wait up to $2 seconds for it to
              # exit, then send KILL if it is still running.
              terminate_group() {
                kill -s TERM -- "-$1" 2>/dev/null || true
                waited=0
                while [ "${waited}" -lt "$2" ] && kill -0 -- "-$1" 2>/dev/null; do
                  /bin/sleep 1
                  waited=$((waited + 1))
                done
                if kill -0 -- "-$1" 2>/dev/null; then
                  /bin/echo "Build process group $1 still running after ${waited}s; sending KILL"
                  kill -s KILL -- "-$1" 2>/dev/null || true
                else
                  /bin/echo "Build process group $1 exited after TERM (${waited}s)"
                fi
              }
              mkdir -p "$(dirname "${PGID_FILE}")" 2>/dev/null || true
              rm -f "${PGID_FILE}" 2>/dev/null || true
              # With job control on, bash no longer redirects a background job's
              # stdin to /dev/null, and this script is itself read from stdin.
              run_build </dev/null &
              build_pid=$!
              # Record the build's process group (set -m makes it the group
              # leader) so an abort can kill it from a separate step, tagged with
              # this build so a stale file is never acted on. Without the record
              # an abort could not stop the build, so do not run it untracked.
              if ! { printf '%s %s\\n' "${build_pid}" "${BUILD_TAG}" > "${PGID_FILE}"; } 2>/dev/null; then
                /bin/echo "Error: could not record build process group in ${PGID_FILE}; terminating build process group ${build_pid}"
                terminate_group "${build_pid}" 10
                wait "${build_pid}" 2>/dev/null || true
                rm -f "${PGID_FILE}" 2>/dev/null || true
                exit 1
              fi
              build_rc=0
              wait "${build_pid}" || build_rc=$?
              # A build can exit while its descendants keep running (e.g.
              # zopen-build's check timeout only kills its direct child), so
              # stop what is left of the process group before cleanup.
              if kill -0 -- "-${build_pid}" 2>/dev/null; then
                /bin/echo "Build process group ${build_pid} still has processes after exit; terminating"
                terminate_group "${build_pid}" 10
              fi
              rm -f "${PGID_FILE}" 2>/dev/null || true
              exit "${build_rc}"
            }
BASH'''
      }
    } catch (org.jenkinsci.plugins.workflow.steps.FlowInterruptedException e) {
      aborted = true
      currentBuild.result = 'ABORTED'
      // Jenkins' abort signal does not reach the build on z/OS, so kill its
      // process group directly. Never let this skip cleanup or change the result.
      try {
        withEnv(["PGID_FILE=${pgidFile}"]) {
          sh(returnStatus: true, script: '''bash -s << \'BASH\'
            set +e
            if [ ! -s "${PGID_FILE}" ]; then
              /bin/echo "No build process group recorded in ${PGID_FILE}; nothing to kill"
              exit 0
            fi
            read -r pgid tag < "${PGID_FILE}"
            if [ "${tag}" != "${BUILD_TAG}" ]; then
              /bin/echo "Process group file is for '${tag}', not ${BUILD_TAG}; not killing"
              exit 0
            fi
            case "${pgid}" in
              ''|*[!0-9]*|0|1)
                /bin/echo "Invalid build process group '${pgid}'; not killing"
                exit 0
                ;;
            esac
            if ! kill -0 -- "-${pgid}" 2>/dev/null; then
              /bin/echo "Build process group ${pgid} has already exited"
              rm -f "${PGID_FILE}"
              exit 0
            fi
            /bin/echo "Sending TERM to build process group ${pgid}"
            kill -s TERM -- "-${pgid}" 2>/dev/null
            waited=0
            while [ "${waited}" -lt 10 ] && kill -0 -- "-${pgid}" 2>/dev/null; do
              sleep 1
              waited=$((waited + 1))
            done
            if kill -0 -- "-${pgid}" 2>/dev/null; then
              /bin/echo "Build process group ${pgid} still running after ${waited}s; sending KILL"
              kill -s KILL -- "-${pgid}" 2>/dev/null
            else
              /bin/echo "Build process group ${pgid} exited after TERM (${waited}s)"
            fi
            rm -f "${PGID_FILE}"
            exit 0
BASH''')
        }
      } catch (killErr) {
        echo "Failed to terminate the build process group: ${killErr}"
      }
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
