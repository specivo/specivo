/* ============================================================
   Application entry — non-Alpine (vanilla) modules.

   Bundled into app.min.js, loaded after Alpine. Each module
   exposes an initX() that wires its listeners; they run on
   DOMContentLoaded (the document is already parsed since the
   bundle is deferred), matching the old monolith's behavior.
   ============================================================ */
import './lib/globals';
import { initCsrf } from './modules/csrf';
import { initHtmxBehaviors } from './modules/htmx-behaviors';
import { initServiceWorker } from './modules/service-worker';
import { initWikiHistory } from './modules/wiki-history';
import { initPageSize } from './modules/page-size';
import { initFontToggle } from './modules/font-toggle';
import { initSidebar } from './modules/sidebar';
import { initCommandPalette } from './modules/command-palette';
import { initColorPicker } from './modules/color-picker';
import { initAvatarUpload } from './modules/avatar-upload';
import { initConfirmDialog } from './modules/confirm-dialog';
import { initModal } from './modules/modal';
import { initVersionSort } from './modules/version-sort';
import { initMermaid } from './modules/mermaid';
import { initSelectAll } from './modules/select-all';
import { initSpendDrill } from './modules/spend-drill';
import { initIssueAiUsage } from './modules/issue-ai-usage';
import { initSwapFocus } from './modules/swap-focus';
import { initSpeechPanel } from './modules/speech-panel';
import { initContextCopy } from './modules/context-copy';
import { initCalendarFeeds } from './modules/calendar-feeds';
import { initMailSourceReveal } from './modules/mail-source-reveal';
import { initFormOutcome } from './modules/form-outcome';
import { initSubmitOnce } from './modules/submit-once';
import { initLinkGraphLoader } from './modules/link-graph-loader';
import { initBoardLanes } from './modules/board-lanes';
import { initBoardDnd } from './modules/board-dnd';
import { initReschedulePreview } from './modules/reschedule-preview';
import { initPageNotice } from './modules/page-notice';
import { initIssueBulkDates } from './modules/issue-bulk-dates';
import { initCalendarNav } from './modules/calendar-nav';
import { initTranscript } from './modules/transcript';
import { initTranscriptImport } from './modules/transcript-import';
import { initTranscriptReview } from './modules/transcript-review';
import { initTranscriptSelect } from './modules/transcript-select';
import { initConversationQuotes } from './modules/conversation-quotes';
import { initRedactionActions } from './modules/redaction-actions';
import { initConversation } from './modules/conversation';
import { initRequestActions } from './modules/request-actions';
import { initRequestInbox } from './modules/request-inbox';
import { initChatRequests } from './modules/chat-requests';
import { initExternalImageCopy } from './modules/external-image-copy';

document.addEventListener('DOMContentLoaded', function () {
    initCsrf();
    initHtmxBehaviors();
    initServiceWorker();
    initWikiHistory();
    initPageSize();
    initFontToggle();
    initSidebar();
    initCommandPalette();
    initColorPicker();
    initAvatarUpload();
    initConfirmDialog();
    initModal();
    initVersionSort();
    initMermaid();
    initSelectAll();
    initSpendDrill();
    initIssueAiUsage();
    initSwapFocus();
    initSpeechPanel();
    initContextCopy();
    initCalendarFeeds();
    initMailSourceReveal();
    initFormOutcome();
    initSubmitOnce();
    initLinkGraphLoader();
    initBoardLanes();
    initBoardDnd();
    initReschedulePreview();
    initPageNotice();
    initIssueBulkDates();
    initCalendarNav();
    initTranscript();
    initTranscriptImport();
    initTranscriptReview();
    initTranscriptSelect();
    initConversationQuotes();
    initRedactionActions();
    initConversation();
    initRequestActions();
    initRequestInbox();
    initChatRequests();
    initExternalImageCopy();
});
