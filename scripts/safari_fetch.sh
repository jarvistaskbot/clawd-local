#!/bin/bash
# safari_fetch.sh — Read a Cloudflare-walled page via real Safari (WebKit).
#
# Why this exists: WebFetch/curl are JA3-fingerprint-blocked (403 / "Just a
# moment") on sites like MakerWorld. A real Safari passes the fingerprint AND
# runs the Cloudflare JS challenge. This shells out to Safari via osascript,
# waits for the page to render, reads document.body.innerText, and ALWAYS
# closes the exact tab it opened (even on error/timeout) so tabs never pile up.
#
# Usage:   bash scripts/safari_fetch.sh "https://example.com/page"
# Output:  rendered page text on stdout. Non-zero exit + stderr msg on failure.
#
# Requires (one-time, already granted on this Mac mini):
#   - Automation consent: Terminal/osascript -> control Safari
#   - Safari > Develop > "Allow JavaScript from Apple Events"

set -euo pipefail

URL="${1:-}"
if [ -z "$URL" ]; then
  echo "usage: safari_fetch.sh <url>" >&2
  exit 2
fi

MAX_WAIT="${SAFARI_FETCH_MAX_WAIT:-35}"   # seconds to wait for CF/render
MAX_CHARS="${SAFARI_FETCH_MAX_CHARS:-40000}"  # truncate body to protect context

/usr/bin/osascript - "$URL" "$MAX_WAIT" "$MAX_CHARS" <<'APPLESCRIPT'
on run argv
    set theURL to item 1 of argv
    set maxWait to (item 2 of argv) as integer
    set maxChars to (item 3 of argv) as integer

    tell application "Safari"
        -- Open in a NEW document; it becomes `document 1` (frontmost).
        make new document with properties {URL:theURL}
        set theText to ""
        set okFlag to false
        try
            -- Poll until the page has really rendered and Cloudflare cleared.
            repeat with i from 1 to maxWait
                delay 1
                try
                    set rs to (do JavaScript "document.readyState" in document 1)
                    set ttl to (do JavaScript "document.title" in document 1)
                    set blen to (do JavaScript "document.body.innerText.length" in document 1) as integer
                on error
                    set rs to ""
                    set ttl to ""
                    set blen to 0
                end try
                -- CF interstitial keeps the title at "Just a moment..." and body tiny.
                if rs is "complete" and ttl does not contain "Just a moment" and blen > 200 then
                    set okFlag to true
                    exit repeat
                end if
            end repeat
            -- Grab whatever rendered, capped to maxChars.
            try
                set theText to (do JavaScript "document.body.innerText.slice(0, " & maxChars & ")" in document 1)
            end try
        on error errMsg
            set theText to "SAFARI_FETCH_ERROR: " & errMsg
        end try
        -- ALWAYS close the exact tab we opened.
        try
            close document 1
        end try
        if okFlag is false and theText is "" then
            set theText to "SAFARI_FETCH_ERROR: page did not render within " & maxWait & "s (still challenged or blank)"
        end if
        return theText
    end tell
end run
APPLESCRIPT
