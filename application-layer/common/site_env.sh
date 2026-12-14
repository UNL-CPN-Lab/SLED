# Code written by Anthropic Claude, direction by Avhi Biswas (2026).
# site_env.sh — source this to get the site.env keys (your accounts, allocations, site paths) as shell variables.
#
#   . "$APP_LAYER/common/site_env.sh"       then   site_need HCC_USER HCC_ACCOUNT   (exits naming any unset key)
#
# site.env.example is read first (placeholders), then site.env on top; a variable already set in the environment
# wins over both. A value still in <angle brackets> counts as unset.
_site_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_site_keep=$(env | grep -E '^(HCC|NERSC|UE|CORE_PUBLIC)_[A-Z_]*=' || true)
set -a
. "$_site_dir/site.env.example"
[ -f "$_site_dir/site.env" ] && . "$_site_dir/site.env"
set +a
while IFS= read -r _kv; do [ -n "$_kv" ] && export "$_kv"; done <<< "$_site_keep"
unset _site_keep _kv
site_need() {
  local k missing=""
  for k in "$@"; do
    case "${!k:-<>}" in *"<"*) missing="$missing $k" ;; esac
  done
  [ -z "$missing" ] && return 0
  echo "fill$missing in $_site_dir/site.env (copy it from site.env.example)" >&2
  exit 1
}
