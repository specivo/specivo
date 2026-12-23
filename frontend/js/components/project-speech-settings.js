/* Project settings → Meetings → Speech service (pages/projects/_speech_settings.html).

   Saves the whole `speech` object with PATCH /api/v1/projects/{key}/ (what it leaves out takes the
   defaults). Language: "auto" (or empty), one code ("th"), or two codes separated by a comma
   ("th, en"). Choosing to delete originals after a conversion needs its own confirmation box
   ticked before the save is sent; the server refuses it through an API key anyway. */
import { apiErrorMessage } from '../lib/api-error';

/** The language field as the API takes it: "auto", one code, or a list of two. */
export function parseLanguage(text) {
    const codes = String(text || '').split(',').map((code) => code.trim()).filter((code) => code.length > 0);
    if (codes.length === 0 || (codes.length === 1 && codes[0] === 'auto')) return 'auto';
    return codes.length === 1 ? codes[0] : codes;
}

function languageText(value) {
    if (Array.isArray(value)) return value.join(', ');
    return value || 'auto';
}

export function projectSpeechSettings(initial) {
    const i18n = initial.i18n || {};
    const stored = initial.settings || {};
    return {
        projectKey: initial.projectKey || '',
        enabled: stored.enabled === true,
        allowRemote: stored.allow_remote_vendors === true,
        autoTranscribe: stored.auto_transcribe === true,
        language: languageText(stored.language),
        diarization: stored.diarization || 'preferred',
        playbackCopy: stored.playback_copy || 'keep_original',
        storedPlayback: stored.playback_copy || 'keep_original',
        replaceConfirmed: false,
        replaceError: '',
        saving: false,
        failed: false,
        message: '',

        needsReplaceConfirm() {
            return this.playbackCopy === 'replace_original' && this.storedPlayback !== 'replace_original';
        },

        /** Show *text* in the status region; cleared first and set a tick later, so a repeat is read again. */
        async say(text, failed) {
            this.message = '';
            await this.$nextTick();
            this.failed = failed;
            this.message = text;
        },

        async save() {
            // aria-disabled, not disabled: a disabled button would drop the keyboard focus.
            if (this.saving) return;
            this.replaceError = '';
            if (this.needsReplaceConfirm() && !this.replaceConfirmed) {
                this.replaceError = i18n.confirmReplace || '';
                this.message = '';
                this.$nextTick(() => {
                    const box = document.getElementById('speech-replace-confirm');
                    if (box) box.focus();
                });
                return;
            }
            this.saving = true;
            const speech = {
                enabled: this.enabled,
                allow_remote_vendors: this.allowRemote,
                auto_transcribe: this.autoTranscribe,
                language: parseLanguage(this.language),
                diarization: this.diarization,
                playback_copy: this.playbackCopy,
            };
            try {
                const res = await spFetch('/api/v1/projects/' + encodeURIComponent(this.projectKey) + '/', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ speech }),
                });
                if (res.ok) {
                    await this.say(i18n.saved || '', false);
                    this.storedPlayback = this.playbackCopy;
                    this.replaceConfirmed = false;
                } else {
                    let body = {};
                    try { body = await res.json(); } catch (_e) { body = {}; }
                    await this.say((i18n.failed || '%(message)s').replace('%(message)s', apiErrorMessage(body, i18n.unknown || '')), true);
                }
            } catch (_e) {
                await this.say(i18n.connectFailed || '', true);
            }
            this.saving = false;
        },
    };
}
