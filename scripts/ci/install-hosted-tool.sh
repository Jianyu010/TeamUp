#!/usr/bin/env bash
# Install one pinned Linux x64 CI binary into the current runner's temporary directory.
set -euo pipefail

case "${1:-}" in
  gitleaks)
    url=https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz
    member=gitleaks
    digest=88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509
    ;;
  actionlint)
    url=https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz
    member=actionlint
    digest=c872d6db8c6bf83a8eaa704fc93999f027d55dffbc63b8a6abdccb47df5f4cd4
    ;;
  shellcheck)
    url=https://github.com/koalaman/shellcheck/releases/download/v0.11.0/shellcheck-v0.11.0.linux.x86_64.tar.xz
    member=shellcheck-v0.11.0/shellcheck
    digest=4da528ddb3a4d1b7b24a59d4e16eb2f5fd960f4bd9a3708a15baddbdf1d5a55b
    ;;
  *)
    echo "Unknown CI tool: ${1:-}" >&2
    exit 2
    ;;
esac

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl --fail --silent --show-error --location --connect-timeout 10 --max-time 90 \
  --retry 3 --output "$tmp/archive" "$url"
tar -xf "$tmp/archive" -C "$tmp" -- "$member"
printf '%s  %s\n' "$digest" "$tmp/$member" | sha256sum --check --quiet
mkdir -p "$RUNNER_TEMP/ci-bin"
install -m 0755 "$tmp/$member" "$RUNNER_TEMP/ci-bin/$1"
echo "$RUNNER_TEMP/ci-bin" >> "$GITHUB_PATH"
