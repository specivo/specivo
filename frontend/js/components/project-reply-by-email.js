/* Project settings → General → Replies by e-mail (pages/projects/_reply_by_email.html).

   Three choices: follow the instance default, on, off. Saved with PATCH /api/v1/projects/{key}/ as
   reply_by_email: null (follow the default), true or false. The initial state and the messages come
   from the section's data attributes, so the template holds no expressions. */
import { apiErrorMessage } from '../lib/api-error';

/** The API value of a choice: null follows the instance default. */
export function replyByEmailValue(choice) {
    if (choice === 'on') return true;
    if (choice === 'off') return false;
    return null;
}

export function projectReplyByEmail() {
    return {
        projectKey: '',
        choice: 'follow',
        saving: false,
        failed: false,
        message: '',
        msg: {},

        init() {
            const data = this.$el.dataset;
            this.projectKey = data.projectKey || '';
            this.choice = data.choice || 'follow';
            this.msg = {
                saved: data.msgSaved || '',
                failed: data.msgFailed || '%(message)s',
                unknown: data.msgUnknown || '',
                connect: data.msgConnect || '',
            };
        },

        async say(text, failed) {
            this.message = '';
            await this.$nextTick();
            this.failed = failed;
            this.message = text;
        },

        async save() {
            if (this.saving) return;
            this.saving = true;
            try {
                const res = await spFetch('/api/v1/projects/' + encodeURIComponent(this.projectKey) + '/', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ reply_by_email: replyByEmailValue(this.choice) }),
                });
                if (res.ok) {
                    await this.say(this.msg.saved, false);
                } else {
                    let body = {};
                    try { body = await res.json(); } catch (_e) { body = {}; }
                    await this.say(this.msg.failed.replace('%(message)s', apiErrorMessage(body, this.msg.unknown)), true);
                }
            } catch (_e) {
                await this.say(this.msg.connect, true);
            }
            this.saving = false;
        },
    };
}
