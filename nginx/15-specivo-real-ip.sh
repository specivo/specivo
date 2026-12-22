#!/bin/sh
# Runs in the nginx image before the template is filled in (the image runs
# /docker-entrypoint.d/ scripts in name order, and stops nginx from starting when
# one fails). It writes the include that makes nginx read the client's address
# from X-Forwarded-For, from the same two settings the app reads:
#
#   TRUSTED_PROXIES       JSON list of the proxies in front of Specivo, e.g.
#                         ["10.213.47.2/32"]; "[]" or unset: nothing is trusted.
#   TRUSTED_PROXY_HOPS    how many proxies stand in front of Specivo (1 to 10).
#
# Only a connection from a listed address may name the client. Invalid values
# are refused here, with a message, rather than written into the configuration.
# SPECIVO_REAL_IP_FILE overrides the output path (tests).
set -eu

out="${SPECIVO_REAL_IP_FILE:-/etc/nginx/specivo-real-ip.inc}"

fail() {
    echo "specivo-real-ip: $*" >&2
    exit 1
}

# Valid IPv4 or IPv6 address, optionally with /prefix. Sets nothing; returns 1 when invalid.
valid_cidr() {
    cidr="$1"
    addr="${cidr%%/*}"
    case "$addr" in
        '' | *[!0-9a-fA-F:.]*) return 1 ;;
    esac
    case "$cidr" in
        */*)
            prefix="${cidr#*/}"
            case "$prefix" in
                '' | *[!0-9]*) return 1 ;;
            esac
            ;;
        *) prefix="" ;;
    esac
    case "$addr" in
        *:*)
            case "$addr" in
                *.*) return 1 ;;
                *:::* | :[!:]* | *[!:]:) return 1 ;;
            esac
            rest="${addr#*::}"
            case "$rest" in
                *::*) return 1 ;;
            esac
            # Without "::" exactly 8 groups; with one, at most 7 (the "::" stands for at least one).
            case "$addr" in
                *::*) want="max" ;;
                *) want="exact" ;;
            esac
            printf '%s\n' "$addr" | awk -F: -v want="$want" '
                { for (i = 1; i <= NF; i++) if (length($i) > 4) exit 1 }
                { n = 0; for (i = 1; i <= NF; i++) if ($i != "") n++ }
                want == "exact" && (NF != 8 || n != 8) { exit 1 }
                want == "max" && (n > 7 || n < 1) { exit 1 }
            ' || return 1
            max=128
            ;;
        *)
            printf '%s\n' "$addr" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || return 1
            printf '%s\n' "$addr" | awk -F. '{ for (i = 1; i <= 4; i++) if ($i + 0 > 255) exit 1 }' || return 1
            max=32
            ;;
    esac
    if [ -n "$prefix" ] && { [ "${#prefix}" -gt 3 ] || [ "$prefix" -gt "$max" ]; }; then
        return 1
    fi
    return 0
}

hops="$(printf '%s' "${TRUSTED_PROXY_HOPS:-1}" | tr -d ' \t\r\n')"
case "$hops" in
    '' | *[!0-9]* | ?????*) fail "TRUSTED_PROXY_HOPS must be a whole number from 1 to 10, got '$hops'" ;;
esac
if [ "$hops" -lt 1 ] || [ "$hops" -gt 10 ]; then
    fail "TRUSTED_PROXY_HOPS must be a whole number from 1 to 10, got '$hops'"
fi

proxies="$(printf '%s' "${TRUSTED_PROXIES:-}" | tr -d ' \t\r\n')"
case "$proxies" in
    '' | '[]') inner="" ;;
    '['*']') 
        inner="${proxies#\[}"
        inner="${inner%]}"
        inner="$(printf '%s' "$inner" | tr -d '"')"
        ;;
    *) fail "TRUSTED_PROXIES must be a JSON list, e.g. [\"10.213.47.2/32\"], got '$proxies'" ;;
esac

set_lines=""
count=0
set -f
for entry in $(printf '%s' "$inner" | tr ',' ' '); do
    valid_cidr "$entry" || fail "TRUSTED_PROXIES: '$entry' is not an IP address or CIDR network"
    set_lines="$set_lines
set_real_ip_from $entry;"
    count=$((count + 1))
done
set +f

if [ "$count" -eq 0 ]; then
    conf="# No trusted proxies (TRUSTED_PROXIES is empty): the connection's address is the client."
else
    if [ "$hops" -gt 1 ]; then
        recursive="on"
    else
        recursive="off"
    fi
    conf="# Written at container start from TRUSTED_PROXIES and TRUSTED_PROXY_HOPS. Do not edit.$set_lines
real_ip_header X-Forwarded-For;
real_ip_recursive $recursive;"
fi

printf '%s\n' "$conf" > "$out"
echo "specivo-real-ip: $count trusted proxies, hops $hops"
