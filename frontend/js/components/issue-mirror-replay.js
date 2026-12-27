/**
 * "Issues that are already open" of the "Mirror issues" panel (_repository_issue_mirror_replay.html):
 * a part of the `projectIssueMirror` component, which mixes these members in.
 *
 * Makes and removes the replay key, which scripts/replay_github_issues.py signs with. Both take
 * effect at once, apart from the panel's Save. The key reaches the page only in the answer that
 * made it, and is shown until it is dismissed or the panel closes.
 */
import { writeClipboard } from '../lib/clipboard.js';

export function issueMirrorReplayPart() {
    return {
        // {replay_key, hook_url} just after a key was made.
        replayShown: null,
        replayCopied: '',
        replayBusy: false,
        replayFailed: false,
        replayMessage: '',

        hasReplayKey() {
            return this.r.has_replay_key === true;
        },

        async makeReplayKey() {
            var res = await this._replayRequest('POST');
            if (!res) return;
            this.replayShown = await res.json();
            this.r.has_replay_key = true;
            this.replayMessage = '';
            this._focusLater('sp-mirror-replay-shown');
        },

        async removeReplayKey() {
            var res = await this._replayRequest('DELETE');
            if (!res) return;
            this.replayShown = null;
            this.r.has_replay_key = false;
            await this._replaySay(this.msg.replayRemoved, false);
            this._focusLater('sp-mirror-replay-make');
        },

        dismissReplayKey() {
            this.replayShown = null;
            this.replayMessage = '';
            this._focusLater('sp-mirror-replay-make');
        },

        /* The answer when it is a good one; else null, with a message. */
        async _replayRequest(method) {
            if (this.replayBusy) return null;
            this.replayBusy = true;
            var res = null;
            try {
                res = await this._request(method, 'replay-key/');
                if (!res.ok) {
                    var body = await res.json().catch(function () { return {}; });
                    var first = (body.errors && body.errors[0]) || {};
                    await this._replaySay(first.message || this.msg.saveFailed, true);
                    res = null;
                }
            } catch (_e) {
                await this._replaySay(this.msg.connectFailed, true);
            }
            this.replayBusy = false;
            return res;
        },

        /* Cleared for a moment, so the same text again is a change and is announced. */
        async _replaySay(text, failed) {
            this.replayMessage = '';
            await this.$nextTick();
            this.replayFailed = failed;
            this.replayMessage = text;
        },

        async copyReplay(field) {
            if (!this.replayShown) return;
            this.replayMessage = '';
            if (!await writeClipboard(this.replayShown[field])) {
                // No clipboard here (plain HTTP): never say "Copied" of a key that is shown once.
                await this._replaySay(this.msg.replayNotCopied, true);
                return;
            }
            this.replayCopied = field;
            var self = this;
            setTimeout(function () { if (self.replayCopied === field) self.replayCopied = ''; }, 2000);
        },

        replayCopyLabel(field) {
            return this.replayCopied === field ? this.msg.copied : this.msg.copy;
        }
    };
}
