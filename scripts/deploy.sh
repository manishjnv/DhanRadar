#!/usr/bin/env bash
# =============================================================================
# DhanRadar — KVM4 deploy script
# Run from the repo root on the KVM4 box.
#
# NEVER-TOUCH (enforced below — never override):
#   - Host /etc/cloudflared/config.yml and the host cloudflared systemd service.
#     That is the SSH lifeline tunnel for the box. DhanRadar uses its own
#     dhanradar-cloudflared CONTAINER; never touch the host service.
#   - Containers/volumes whose names start with etip_, roadmap, trendsmap.
#   - pkill / killall — can self-kill the SSH shell (known incident).
#   - Bare docker stop / docker rm / docker system prune.
#
# Every Docker operation in this script is scoped to:
#   docker compose -p dhanradar -f docker-compose.yml ...
# =============================================================================

set -euo pipefail

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
COMPOSE="docker compose -p dhanradar -f docker-compose.yml"

# Health-poll settings
POLL_INTERVAL=5          # seconds between health checks
DB_TIMEOUT=120           # max seconds to wait for postgres + redis
APP_TIMEOUT=120          # max seconds to wait for fastapi + nextjs

# Colours (safe — only used in terminal messages, not in logic)
RED='\033[0;31m'
YELLOW='\033[1;33m'
GREEN='\033[0;32m'
RESET='\033[0m'

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

info()  { echo -e "${GREEN}[deploy]${RESET} $*"; }
warn()  { echo -e "${YELLOW}[warn]${RESET}  $*" >&2; }
fail()  { echo -e "${RED}[FATAL]${RESET} $*" >&2; exit 1; }
abort() { echo -e "${RED}[abort]${RESET} $*" >&2; exit 1; }

# sync_role_password <role> <env-var> — set a Postgres role's password from .env (B80/B81).
# Host-read + SQL-escaped + piped via STDIN so the password never appears in `ps` (no -c arg);
# ALTER ROLE … PASSWORD is redacted in Postgres logs by default. Owner role/db hardcoded to match
# the fresh-DB tripwire (compose pins POSTGRES_USER/DB = dhanradar). Skips (warn) when unset.
sync_role_password() {
    local role="$1" var="$2"
    if grep -q "^${var}=." .env 2>/dev/null; then
        info "Syncing ${role} role password from .env…"
        local pw esc
        pw="$(grep -m1 "^${var}=" .env | cut -d= -f2-)"
        esc="${pw//\'/\'\'}"
        printf "ALTER ROLE %s PASSWORD '%s';" "${role}" "${esc}" \
            | $COMPOSE exec -T dhanradar-postgres psql -U dhanradar -d dhanradar -v ON_ERROR_STOP=1 \
            || abort "Failed to set ${role} password (role missing? run migrations first)."
        unset pw esc
    else
        warn "${var} not set in .env — ${role} not configured (its RLS-bound / bypass path is inactive)."
    fi
}

# wait_healthy <service-name> <timeout-secs>
# Polls the Docker health status of the given compose service until it is
# "healthy" or the timeout is exceeded.  Aborts on timeout.
wait_healthy() {
    local service="$1"
    local timeout="$2"
    local elapsed=0
    local seen=0   # have we ever resolved a container id for this service?

    info "Waiting for ${service} to become healthy (timeout ${timeout}s)…"

    while true; do
        # Resolve the container id for this compose service
        # `|| true`: under `set -o pipefail`, `… | head -1` can exit 141 (SIGPIPE)
        # and abort the whole deploy mid-wait. Never let the probe kill the run.
        local cid
        cid=$($COMPOSE ps -q "${service}" 2>/dev/null | head -1 || true)

        if [[ -n "${cid}" ]]; then
            seen=1
            local status
            status=$(docker inspect --format '{{.State.Health.Status}}' "${cid}" 2>/dev/null || echo "unknown")
            if [[ "${status}" == "healthy" ]]; then
                info "${service} is healthy."
                return 0
            fi
        fi

        if (( elapsed >= timeout )); then
            if (( seen == 0 )); then
                # Container never came up at all — surface the likely cause instead
                # of just "unhealthy" (build/up failed, or the Docker daemon is down).
                abort "${service} container never started within ${timeout}s (build/up failed or Docker daemon down?). Check: $COMPOSE ps; $COMPOSE logs ${service}"
            fi
            abort "${service} did not become healthy within ${timeout}s. Check logs: $COMPOSE logs ${service}"
        fi

        sleep "${POLL_INTERVAL}"
        elapsed=$(( elapsed + POLL_INTERVAL ))
    done
}

# -----------------------------------------------------------------------------
# Deploy safety (RCA 2026-12-06: a rebuild pulled a broken dependency, the API
# crash-looped, and no previous image was left to go back to).
#   1. keep_previous_images — before the build, tag the image each RUNNING app
#      container uses as :previous.
#   2. start_test — after the build, import the app and the Celery app on the new
#      images in throwaway containers. A failure aborts BEFORE anything is
#      recreated, so the running stack is unchanged.
#   3. rollback_app — when a recreated service does not become healthy, put the
#      :previous images back, and remember the bad commit so the every-minute
#      poller does not redeploy it in a loop.
# -----------------------------------------------------------------------------
APP_SERVICES=(
    dhanradar-fastapi dhanradar-nextjs
    dhanradar-celery-batch dhanradar-celery-mood
    dhanradar-celery-misc  dhanradar-celery-beat
)
ROLLED_BACK_MARKER="${DHANRADAR_STATE_DIR:-/var/lib/dhanradar}/rolled-back-sha"

# Compose names a built image <project>-<service>; the project is `dhanradar`.
image_of() { echo "dhanradar-$1"; }

keep_previous_images() {
    local svc cid img_id
    for svc in "${APP_SERVICES[@]}"; do
        cid=$($COMPOSE ps -q "${svc}" 2>/dev/null | head -1 || true)
        [[ -n "${cid}" ]] || continue
        # The image of the RUNNING container, not `:latest`: after a failed deploy
        # `:latest` is the bad build, and that must never become the rollback target.
        img_id=$(docker inspect --format '{{.Image}}' "${cid}" 2>/dev/null || true)
        [[ -n "${img_id}" ]] || continue
        docker tag "${img_id}" "$(image_of "${svc}"):previous" \
            || warn "Could not tag the running image of ${svc} as :previous (no rollback for it)."
    done
    info "Running images kept as :previous."
}

refuse_rolled_back_commit() {
    local head bad
    head=$(git rev-parse HEAD 2>/dev/null || echo "unknown")
    bad=$(cat "${ROLLED_BACK_MARKER}" 2>/dev/null || true)
    if [[ -n "${bad}" && "${bad}" == "${head}" && "${DEPLOY_FORCE:-0}" != "1" ]]; then
        abort "Commit ${head:0:7} was rolled back by an earlier deploy (unhealthy). Not deploying it again. Merge a fix, or re-run with DEPLOY_FORCE=1."
    fi
}

start_test() {
    info "Start test on the new images (running containers are not touched)…"
    # </dev/null: `compose run` must not swallow the caller's stdin (ssh / cron).
    $COMPOSE run --rm --no-deps -T dhanradar-fastapi \
        python -c "import dhanradar.main" </dev/null \
        || abort "Start test FAILED: the API does not start on the new image. Nothing was recreated; the running stack is unchanged."
    # All four Celery services build from the same backend image; importing the
    # Celery app imports every task module.
    $COMPOSE run --rm --no-deps -T dhanradar-celery-batch \
        python -c "import dhanradar.celery_app" </dev/null \
        || abort "Start test FAILED: the Celery app does not start on the new image. Nothing was recreated; the running stack is unchanged."
    info "Start test passed."
}

# rollback_app <service>… — restore the :previous image of each named service.
rollback_app() {
    warn "Service did not become healthy — rolling back: $*"
    local svc img restored=()
    for svc in "$@"; do
        img=$(image_of "${svc}")
        if docker image inspect "${img}:previous" &>/dev/null; then
            docker tag "${img}:previous" "${img}:latest" && restored+=("${svc}")
        else
            warn "No :previous image for ${svc} — it stays on the new image."
        fi
    done
    if (( ${#restored[@]} > 0 )); then
        $COMPOSE up -d --no-build --no-deps "${restored[@]}" \
            || warn "Rollback 'up' failed. Check: $COMPOSE ps"
        for svc in "${restored[@]}"; do
            case "${svc}" in
                dhanradar-fastapi|dhanradar-nextjs)
                    ( wait_healthy "${svc}" "${APP_TIMEOUT}" ) \
                        || warn "${svc} is NOT healthy on the previous image either. Check: $COMPOSE logs ${svc}" ;;
            esac
        done
    fi
    mkdir -p "$(dirname "${ROLLED_BACK_MARKER}")" 2>/dev/null || true
    git rev-parse HEAD > "${ROLLED_BACK_MARKER}" 2>/dev/null \
        || warn "Could not write ${ROLLED_BACK_MARKER} — the poller may retry this commit."
    abort "Deploy ROLLED BACK to the previous images (${restored[*]:-none restored}). Migrations are additive and stay applied. Check logs: $COMPOSE logs $1"
}

# -----------------------------------------------------------------------------
# Preflight checks (run before deploy and rollback)
# -----------------------------------------------------------------------------
preflight() {
    # Must run from the repo root (docker-compose.yml present)
    if [[ ! -f "docker-compose.yml" ]]; then
        abort "docker-compose.yml not found. Run this script from the repo root."
    fi

    # .env must exist
    if [[ ! -f ".env" ]]; then
        abort ".env not found at repo root. Create it from .env.example and fill all secrets (see docs/infra-notes.md)."
    fi

    # docker compose must be available
    if ! docker compose version &>/dev/null; then
        abort "'docker compose' is not available. Install Docker Engine with the Compose plugin."
    fi

    # Warn if not on main
    local branch
    branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "unknown")
    if [[ "${branch}" != "main" ]]; then
        warn "Current branch is '${branch}', not 'main'. The GitHub production environment is main-gated. Proceed with caution."
    fi

    # Print summary
    local sha
    sha=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
    info "Preflight OK — branch: ${branch}  sha: ${sha}"
}

# -----------------------------------------------------------------------------
# status subcommand
# -----------------------------------------------------------------------------
cmd_status() {
    info "Service status:"
    $COMPOSE ps

    echo ""
    info "Per-service health:"
    local services=(
        dhanradar-postgres
        dhanradar-redis
        dhanradar-fastapi
        dhanradar-nextjs
        dhanradar-celery-batch
        dhanradar-celery-mood
        dhanradar-celery-misc
        dhanradar-celery-beat
        dhanradar-cloudflared
    )
    for svc in "${services[@]}"; do
        local cid
        cid=$($COMPOSE ps -q "${svc}" 2>/dev/null | head -1 || true)
        if [[ -z "${cid}" ]]; then
            echo "  ${svc}: not running"
        else
            local hstatus
            hstatus=$(docker inspect --format '{{.State.Health.Status}}' "${cid}" 2>/dev/null || echo "no-healthcheck")
            local rstatus
            rstatus=$(docker inspect --format '{{.State.Status}}' "${cid}" 2>/dev/null || echo "unknown")
            echo "  ${svc}: state=${rstatus}  health=${hstatus}"
        fi
    done
}

# -----------------------------------------------------------------------------
# deploy subcommand
# -----------------------------------------------------------------------------
cmd_deploy() {
    preflight
    refuse_rolled_back_commit

    # 1. Build images (keep the running ones first, start-test the new ones after)
    keep_previous_images
    info "Building images…"
    $COMPOSE build
    start_test

    # 2. Bring up the data tier
    info "Starting data tier (postgres + redis)…"
    # B100: start them if stopped, but never recreate on a routine deploy (a shared
    # `.env` edit would otherwise bounce the DB); DEPLOY_INFRA=1 allows recreation.
    if [ "${DEPLOY_INFRA:-0}" = "1" ]; then
        $COMPOSE up -d dhanradar-postgres dhanradar-redis
    else
        $COMPOSE up -d --no-recreate dhanradar-postgres dhanradar-redis
    fi

    # 3. Wait for data tier to be healthy
    wait_healthy dhanradar-postgres "${DB_TIMEOUT}"
    wait_healthy dhanradar-redis    "${DB_TIMEOUT}"

    # 3b. Fresh-DB tripwire (SEV1 2026-06-11): if the database has no
    #     alembic_version table, either this is a genuinely fresh install OR the
    #     data volume was silently lost (the postgres recreate data-loss class).
    #     Refuse to migrate-over-the-top unless the operator explicitly says
    #     this fresh state is expected (DHANRADAR_ALLOW_FRESH_DB=1).
    if ! $COMPOSE exec -T dhanradar-postgres \
        psql -U dhanradar -d dhanradar -tAc \
        "SELECT 1 FROM information_schema.tables WHERE table_name='alembic_version'" \
        | grep -q 1; then
      if [ "${DHANRADAR_ALLOW_FRESH_DB:-0}" != "1" ]; then
        fail "DB has NO alembic_version table — possible DATA-VOLUME LOSS. \
If a fresh database is truly expected, re-run with DHANRADAR_ALLOW_FRESH_DB=1."
      fi
      info "Fresh database explicitly allowed (DHANRADAR_ALLOW_FRESH_DB=1)."
    fi

    # 4. Run migrations on the NEW image before serving traffic.
    #    Pre-serve ordering: the new code must never run against the old schema.
    #    DhanRadar migrations are additive, so the old code is safe on the new schema.
    info "Running Alembic migrations (alembic upgrade head)…"
    # -T: no pseudo-TTY — required when run non-interactively over SSH (else
    # `compose run` errors "the input device is not a TTY").
    # `python -m alembic` (NOT bare `alembic`): the package is copied to /app but
    # not pip-installed, so only an invocation that puts CWD on sys.path can import
    # `dhanradar` from alembic/env.py. uvicorn does this implicitly; bare `alembic`
    # does not (ModuleNotFoundError). `python -m` adds CWD, matching the CI job.
    $COMPOSE run --rm -T dhanradar-fastapi python -m alembic upgrade head

    # 4b. (B80/B81) Sync the DB role passwords from .env onto the roles (created by migrations
    #     0051/0053) BEFORE `up`, so the app connects as the least-privilege dhanradar_app (RLS-bound)
    #     and cross-user readers (admin/Celery/webhooks) as the BYPASSRLS dhanradar_admin. Each is
    #     idempotent (re-asserts every deploy) and skipped-with-a-warning when unset (the role's path
    #     then falls back per config.py — no outage). See sync_role_password above.
    sync_role_password dhanradar_app DHANRADAR_APP_DB_PASSWORD
    sync_role_password dhanradar_admin DHANRADAR_ADMIN_DB_PASSWORD

    # 5. Recreate ONLY the app services (B100: routine deploys must not touch
    #    postgres/redis/cloudflared/autoheal — see note below).
    #
    #    B100 root cause: every service shares `env_file: .env` (single secrets
    #    file). Any .env edit changes the resolved config hash for ALL services,
    #    so a bare `$COMPOSE up -d` (no service list) recreates EVERYTHING whose
    #    hash changed — including dhanradar-cloudflared, which drops the tunnel
    #    (and the SSH-over-tunnel path) for ~2min while it restarts, and
    #    postgres/redis, which briefly drop connections. This happened on every
    #    code-only deploy (~14/day), not just infra changes.
    #    Fix: `--no-deps` limits `up` to exactly the named app services, in a
    #    safe order (backend before nextjs/workers, each health-waited before
    #    the next), so unrelated infra containers are never touched by a normal
    #    code deploy — compose already skips a service whose own resolved
    #    config didn't change; the bug was forcing ALL services into one `up`.
    #    Infra (postgres/redis/cloudflared/autoheal) is recreated only when
    #    DEPLOY_INFRA=1 is set explicitly (tunnel/db config actually changed).
    info "Starting app services (fastapi)…"
    $COMPOSE up -d --no-deps dhanradar-fastapi
    # Subshell: wait_healthy ends with `exit 1` on timeout; here that must lead to
    # the rollback, not straight out of the script.
    ( wait_healthy dhanradar-fastapi "${APP_TIMEOUT}" ) \
        || rollback_app dhanradar-fastapi

    info "Starting app services (nextjs)…"
    $COMPOSE up -d --no-deps dhanradar-nextjs
    ( wait_healthy dhanradar-nextjs "${APP_TIMEOUT}" ) \
        || rollback_app dhanradar-nextjs dhanradar-fastapi

    info "Starting Celery workers + beat…"
    $COMPOSE up -d --no-deps \
        dhanradar-celery-batch dhanradar-celery-mood \
        dhanradar-celery-misc  dhanradar-celery-beat

    if [ "${DEPLOY_INFRA:-0}" = "1" ]; then
        warn "DEPLOY_INFRA=1 — also recreating cloudflared/autoheal if their config changed (postgres/redis handled in step 2)."
        $COMPOSE up -d dhanradar-cloudflared dhanradar-autoheal
    else
        # Start (never recreate) the tunnel + autoheal: covers a fresh box / reboot where they are
        # stopped or missing, without bouncing a running tunnel (adversarial review of B100).
        $COMPOSE up -d --no-recreate dhanradar-cloudflared dhanradar-autoheal
        info "DEPLOY_INFRA not set — infra started only if stopped, never recreated (set DEPLOY_INFRA=1 to recreate after a tunnel/db config change)."
    fi

    # 7. Smoke test — curl the health endpoint from inside the fastapi container
    info "Running smoke test against /api/v1/health…"
    local smoke_exit=0
    $COMPOSE exec -T dhanradar-fastapi \
        python -c \
        "import urllib.request,sys; r=urllib.request.urlopen('http://localhost:8000/api/v1/health'); sys.exit(0 if r.status==200 else 1)" \
        || smoke_exit=$?

    if (( smoke_exit != 0 )); then
        abort "Smoke test FAILED — /api/v1/health did not return 200. Check logs: $COMPOSE logs dhanradar-fastapi"
    fi

    info "Smoke test passed — API returned 200."
    info "Deploy complete."
    echo ""
    cmd_status
}

# -----------------------------------------------------------------------------
# rollback subcommand
# -----------------------------------------------------------------------------
cmd_rollback() {
    local ref="${1:-}"

    echo ""
    echo -e "${RED}╔══════════════════════════════════════════════════════════════════╗${RESET}"
    echo -e "${RED}║  ROLLBACK WARNING                                                ║${RESET}"
    echo -e "${RED}║                                                                  ║${RESET}"
    echo -e "${RED}║  This subcommand redeploys the app at the specified git ref.     ║${RESET}"
    echo -e "${RED}║  It does NOT run alembic downgrade — schema is left as-is.      ║${RESET}"
    echo -e "${RED}║  For schema downgrade (DANGEROUS, can destroy data), follow the  ║${RESET}"
    echo -e "${RED}║  MANUAL procedure in docs/ops/deploy-runbook.md §6b.            ║${RESET}"
    echo -e "${RED}║  B37 (DB backup) must exist and be verified before any downgrade.║${RESET}"
    echo -e "${RED}╚══════════════════════════════════════════════════════════════════╝${RESET}"
    echo ""

    if [[ -z "${ref}" ]]; then
        abort "Usage: $0 rollback <git-ref>  (e.g. a commit SHA or tag)"
    fi

    preflight

    local current_sha
    current_sha=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
    info "Current HEAD: ${current_sha}"
    info "Rollback target ref: ${ref}"

    # Resolve the ref to a short SHA so the operator can confirm
    local target_sha
    target_sha=$(git rev-parse --short "${ref}" 2>/dev/null) \
        || abort "Cannot resolve git ref '${ref}'. Fetch first if needed: git fetch origin"

    info "Resolved target SHA: ${target_sha}"

    local current_full
    current_full=$(git rev-parse HEAD 2>/dev/null || echo "")
    local target_full
    target_full=$(git rev-parse "${ref}" 2>/dev/null || echo "")

    if [[ "${current_full}" == "${target_full}" ]]; then
        info "Working tree is already at ${target_sha}. Running deploy…"
    else
        warn "Working tree is at ${current_sha}, not at the rollback target ${target_sha}."
        warn "Please check out the target ref manually, then re-run:"
        warn "  git checkout ${ref}"
        warn "  bash scripts/deploy.sh deploy"
        abort "Rollback aborted — check out the desired ref first, then run 'deploy'."
    fi

    # If already at the desired ref, just redeploy
    cmd_deploy
}

# -----------------------------------------------------------------------------
# help subcommand
# -----------------------------------------------------------------------------
cmd_help() {
    cat <<'EOF'
DhanRadar deploy script — run from the repo root on the KVM4 box.

Usage:
  bash scripts/deploy.sh [subcommand]

Subcommands:
  deploy              Build images, migrate, bring up all 9 services (default).
  status              Show per-service state and health.
  rollback <ref>      Redeploy at <ref> (app-only; does NOT touch schema).
                      Check out the desired ref first, then this command re-deploys.
                      For schema downgrade see docs/ops/deploy-runbook.md §6b.
  help                Show this message.

Safety rules enforced by this script:
  - Every Docker op is scoped to: docker compose -p dhanradar -f docker-compose.yml
  - Never bare docker stop/rm/prune.
  - Never pkill/killall.
  - Never touches host cloudflared service/config (SSH lifeline — not ours).
  - Migrations run pre-serve on the new image, before app traffic.
  - Smoke test gates the deploy; non-200 aborts with a non-zero exit.
  - Routine deploys recreate ONLY fastapi/nextjs/celery-* (--no-deps, rolling,
    health-waited). postgres/redis/cloudflared/autoheal are left untouched
    unless DEPLOY_INFRA=1 is set (B100 — no tunnel/DB outage on code deploys).

Env vars:
  DEPLOY_INFRA=1      Also recreate postgres/redis/cloudflared/autoheal if
                      their resolved config changed (tunnel/db config edits).
  DHANRADAR_ALLOW_FRESH_DB=1   Allow migrating a DB with no alembic_version table.
  DEPLOY_FORCE=1      Deploy a commit that an earlier deploy rolled back.

Deploy safety: the running images are kept as :previous, the new images are
start-tested before any container is recreated, and an unhealthy API or web
container is rolled back to :previous automatically.

See docs/ops/deploy-runbook.md for the full runbook.
EOF
}

# -----------------------------------------------------------------------------
# Entrypoint
# -----------------------------------------------------------------------------
SUBCOMMAND="${1:-deploy}"

case "${SUBCOMMAND}" in
    deploy)
        cmd_deploy
        ;;
    status)
        cmd_status
        ;;
    rollback)
        cmd_rollback "${2:-}"
        ;;
    help|--help|-h)
        cmd_help
        ;;
    *)
        abort "Unknown subcommand '${SUBCOMMAND}'. Run '$0 help' for usage."
        ;;
esac
