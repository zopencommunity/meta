// Weekly zopen package-cache cleanup for z/OS Jenkins nodes.
//
// Schedule during a quiet window: this removes cached packages older than
// CACHE_MAX_AGE_DAYS from each node. Each node has its own cache.
//
// Parameters:
//   CLEANUP_NODES       Comma-separated Jenkins node labels
//   CACHE_MAX_AGE_DAYS  Retain cached packages newer than this many days

def cleanupNodes = params.CLEANUP_NODES ?: "node209,node210,node139"
def maxAgeDays = params.CACHE_MAX_AGE_DAYS ?: "30"

properties([
  pipelineTriggers([cron('H 2 * * 0')]),
  parameters([
    string(
      name: 'CLEANUP_NODES',
      defaultValue: 'node209,node210,node139',
      description: 'Comma-separated Jenkins node labels to clean'
    ),
    string(
      name: 'CACHE_MAX_AGE_DAYS',
      defaultValue: '30',
      description: 'Remove cached packages older than this many days'
    )
  ]),
  disableConcurrentBuilds()
])

def cleanByNode = [:]

cleanupNodes.tokenize(',').each { rawNode ->
  def targetNode = rawNode.trim()
  if (!targetNode) {
    return
  }

  cleanByNode[targetNode] = {
    node(targetNode) {
      deleteDir()
      try {
      stage("Clean cache on ${targetNode}") {
        timeout(time: 60, unit: 'MINUTES') {
          sh """
            export _BPXK_AUTOCVT=ON
            export ZOPEN_IS_BOT=1
            set +e
            . /jenkins/.env
            set -e
            unset _TAG_REDIR_IN _TAG_REDIR_ERR _TAG_REDIR_OUT

            echo "Node: \$(uname -n)"
            echo "ZOPEN_CACHE_PATH=\${ZOPEN_CACHE_PATH:-<zopen default>}"
            echo "Removing older cached versions and entries older than ${maxAgeDays} days"

            zopen clean -c --keep-latest --all --older-than ${maxAgeDays} -v
            zopen clean -m

            if [ -n "\${ZOPEN_CACHE_PATH}" ]; then
              du -sk "\${ZOPEN_CACHE_PATH}" 2>/dev/null || true
            fi
          """
        }
      }
      } finally {
        deleteDir()
      }
    }
  }
}

if (cleanByNode.isEmpty()) {
  error "No cleanup nodes were specified"
}

parallel cleanByNode
