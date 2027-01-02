// DoorOpener admin panel: login, log, users and statistics, without any library.
// The server passes its settings as data- attributes; BASE is the path the panel is
// served under: '' on DoorOpener's own port, the path of the proxy it is embedded through.
const BASE = document.body.dataset.base || '';
const CSRF_TOKEN = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const TOAST_MS = 3500;

// What the log's statuses mean, in the panel's words. One that is not here shows as it is.
const STATUS_LABELS = {
    SUCCESS: 'Opened',
    FAILURE: 'Did not open',
    AUTH_FAILURE: 'Wrong PIN',
    INVALID_FORMAT: 'Not a PIN',
    BLOCKED: 'Blocked',
    DISABLED: 'User disabled',
    NOT_ALLOWED: 'Door not allowed',
    NOT_YET_VALID: 'Not valid yet',
    EXPIRED: 'Expired',
    USED_UP: 'Used up',
    OUTSIDE_SCHEDULE: 'Outside hours',
    GLOBAL_THRESHOLD: 'Many refused tries',
    CHOICE: 'Asked which door',
    SWITCHED_OFF: 'Guest switched off',
    ADMIN_SUCCESS: 'Admin login',
    ADMIN_FAILURE: 'Admin login failed',
    ADMIN_BLOCKED: 'Admin login blocked',
    ADMIN_LOGS_CLEAR: 'Log cleared',
    ADMIN_USER_CREATE: 'User added',
    ADMIN_USER_UPDATE: 'User changed',
    ADMIN_USER_DELETE: 'User deleted',
};
const GOOD_STATUSES = ['SUCCESS', 'ADMIN_SUCCESS'];
const NEUTRAL_STATUSES = ['CHOICE', 'SWITCHED_OFF', 'ADMIN_LOGS_CLEAR', 'ADMIN_USER_CREATE', 'ADMIN_USER_UPDATE', 'ADMIN_USER_DELETE'];

let allLogs = [];
let allUsers = [];
let allDoors = [];  // the configured doors: [{id, name, icon, battery}]

const byId = (id) => document.getElementById(id);

// XSS-safe escaping utilities
const _escDiv = document.createElement('div');
function escapeHtml(str) {
    if (!str) return '';
    _escDiv.textContent = str;
    return _escDiv.innerHTML;
}
function escapeAttr(str) {
    if (!str) return '';
    return str.replace(/[&"'<>]/g, c => ({'&':'&amp;','"':'&quot;',"'":'&#39;','<':'&lt;','>':'&gt;'}[c]));
}

// One request to the server: the answer's data, or an Error with the server's message.
async function api(path, method = 'GET', body = undefined) {
    const res = await fetch(BASE + path, {
        method,
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF_TOKEN },
        credentials: 'same-origin',
        cache: 'no-store',
        body: body && JSON.stringify(body),
    });
    if (res.status === 401) {
        // The login ran out: the reloaded page asks for it again. Never settling keeps
        // the caller from showing an error or an empty list in the meantime.
        window.location.reload();
        return new Promise(() => {});
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'error ' + res.status);
    return data;
}

// Runs a request with its button switched off, so a double click cannot send it twice.
// Says what failed and returns false then.
async function run(button, what, action) {
    if (button) button.disabled = true;
    try {
        await action();
        return true;
    } catch (e) {
        showToast(`${what} failed: ${e.message}`, 'error');
        return false;
    } finally {
        if (button) button.disabled = false;
    }
}

// ---------------------------------------------------------------------------
// Login (only on DoorOpener's own port)
// ---------------------------------------------------------------------------
async function login(event) {
    event.preventDefault();
    const button = byId('loginBtn');
    button.disabled = true;
    byId('loginError').textContent = '';
    try {
        await api('/admin/auth', 'POST', { password: byId('adminPassword').value });
        window.location.reload();  // the server renders the dashboard
    } catch (e) {
        byId('loginError').textContent = e.message;
        button.disabled = false;
    }
}

function logout() {
    // The page only goes away once the server ended the login: a failed logout must not look like one.
    run(byId('logoutBtn'), 'Log out', async () => {
        await api('/admin/logout', 'POST');
        window.location.reload();
    });
}

// Counts down the login, and goes back to the login page when it ends.
function showTimeLeft() {
    const el = byId('timeLeft');
    if (!el) return;
    const endsAt = Date.now() + Number(el.dataset.seconds) * 1000;
    const update = () => {
        const seconds = Math.ceil((endsAt - Date.now()) / 1000);
        if (seconds <= 0) {
            clearInterval(timer);
            window.location.reload();
            return;
        }
        el.textContent = seconds > 60 ? `Signed in for ${Math.ceil(seconds / 60)} more minutes` : `Signed in for ${seconds} more s`;
    };
    const timer = setInterval(update, 1000);
    update();
}

// ---------------------------------------------------------------------------
// Log
// ---------------------------------------------------------------------------
async function loadLogs() {
    await run(byId('refreshLogsBtn'), 'Loading the log', async () => {
        allLogs = (await api('/admin/logs')).logs;
        fillFilter('filterUser', 'All users', allLogs.map(log => log.user).filter(Boolean), user => user);
        fillFilter('filterStatus', 'All statuses', allLogs.map(log => log.status), statusLabel);
        renderLogs();
    });
}

function statusLabel(status) {
    return STATUS_LABELS[status] || status;
}

// The values the log holds, keeping the one picked while it is still there.
function fillFilter(id, all, values, label) {
    const select = byId(id);
    const picked = select.value;
    const options = [...new Set(values)].sort((a, b) => label(a).localeCompare(label(b)));
    select.replaceChildren(new Option(all, ''), ...options.map(value => new Option(label(value), value)));
    if (options.includes(picked)) select.value = picked;
}

const LOG_ORDER = {
    time: (a, b) => b.timestamp.localeCompare(a.timestamp),
    time_asc: (a, b) => a.timestamp.localeCompare(b.timestamp),
    user: (a, b) => (a.user || '').localeCompare(b.user || ''),
    status: (a, b) => statusLabel(a.status).localeCompare(statusLabel(b.status)),
};

function renderLogs() {
    const user = byId('filterUser').value;
    const status = byId('filterStatus').value;
    const logs = allLogs
        .filter(log => (!user || log.user === user) && (!status || log.status === status))
        .sort(LOG_ORDER[byId('sortBy').value]);
    byId('logTableBody').innerHTML = logs.map(log => {
        const kind = GOOD_STATUSES.includes(log.status) ? ' good' : NEUTRAL_STATUSES.includes(log.status) ? '' : ' bad';
        return `
            <tr>
                <td data-label="Time" class="nowrap">${escapeHtml(formatTime(log.timestamp))}</td>
                <td data-label="Status"><span class="badge${kind}">${escapeHtml(statusLabel(log.status))}</span></td>
                <td data-label="User">${escapeHtml(log.user || 'Unknown')}</td>
                <td data-label="Details">${escapeHtml(log.details || '-')}</td>
                <td data-label="IP address">${escapeHtml(log.ip)}</td>
            </tr>`;
    }).join('') || '<tr><td colspan="5" class="empty">Nothing in the log</td></tr>';
}

// An ISO time in the browser's own format; anything else as it is.
function formatTime(timestamp) {
    const date = new Date(timestamp);
    return isNaN(date) ? timestamp : date.toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' });
}

function openClearLog() {
    showModal('Clear the log', '<p>This removes every entry, and the statistics with them. It cannot be undone.</p>', async () => {
        await api('/admin/logs/clear', 'POST', { mode: 'all' });
        showToast('Log cleared');
        await loadLogs();
    }, { ok: 'Clear log', danger: true });
}

function setCompact(enabled) {
    byId('dashboard').classList.toggle('compact', enabled);
    byId('compactToggle').checked = enabled;
    try { localStorage.setItem('admin_compact', enabled ? '1' : '0'); } catch (e) { /* no storage: not remembered */ }
}

function storedCompact() {
    try { return localStorage.getItem('admin_compact') === '1'; } catch (e) { return false; }
}

// ---------------------------------------------------------------------------
// Users
// ---------------------------------------------------------------------------
async function loadUsers() {
    await run(null, 'Loading the users', async () => {
        const data = await api('/admin/users');
        allUsers = data.users;
        allDoors = data.doors;
        renderUsers();
    });
}

function renderUsers() {
    const time = (s) => s ? escapeHtml(formatTime(s)) : '-';
    byId('usersTableBody').innerHTML = allUsers.map(u => {
        const name = escapeAttr(u.username);
        // An expired guest needs a new end date, so Enable opens the editor for them.
        const toggle = (!u.active && u.finished === 'EXPIRED') ? 'edit' : u.active ? 'disable' : 'enable';
        return `
            <tr>
                <td data-label="User"><b>${escapeHtml(u.username)}</b></td>
                <td data-label="Enabled"><span class="badge${u.active ? ' good' : ''}">${escapeHtml(describeEnabled(u))}</span></td>
                <td data-label="Doors">${escapeHtml(describeDoors(u.doors))}</td>
                <td data-label="Access">${escapeHtml(describeAccess(u.access, u))}</td>
                <td data-label="Created">${time(u.created_at)}</td>
                <td data-label="Last used">${time(u.last_used_at)}</td>
                <td data-label="Times used">${Number(u.times_used) || 0}</td>
                <td><div class="actions">
                    <button type="button" class="btn small" data-action="edit" data-user="${name}">Edit</button>
                    <button type="button" class="btn small" data-action="${toggle}" data-user="${name}">${u.active ? 'Disable' : 'Enable'}</button>
                    <button type="button" class="btn small danger" data-action="delete" data-user="${name}">Delete</button>
                </div></td>
            </tr>`;
    }).join('') || '<tr><td colspan="8" class="empty">No users yet</td></tr>';
}

function onUserAction(event) {
    const button = event.target.closest('[data-action]');
    if (!button) return;
    const { action, user } = button.dataset;
    if (action === 'edit') openEditUser(user);
    else if (action === 'delete') openDeleteUser(user);
    else setActive(button, user, action === 'enable');
}

const userPath = (username) => '/admin/users/' + encodeURIComponent(username);

function setActive(button, username, active) {
    run(button, active ? 'Enable' : 'Disable', async () => {
        await api(userPath(username), 'PUT', { active });
        showToast('User ' + (active ? 'enabled' : 'disabled'));
        await loadUsers();
    });
}

function openDeleteUser(username) {
    showModal('Delete user', `<p>Delete <b>${escapeHtml(username)}</b>? The PIN stops working at once.</p>`, async () => {
        await api(userPath(username), 'DELETE');
        showToast('User deleted');
        await loadUsers();
    }, { ok: 'Delete', danger: true });
}

function describeEnabled(u) {
    if (u.active) return 'Yes';
    const when = u.finished_at ? ' ' + new Date(u.finished_at).toLocaleDateString([], { day: 'numeric', month: 'short' }) : '';
    if (u.finished === 'EXPIRED') return 'No · expired' + when;
    if (u.finished === 'USED_UP') return 'No · used up' + when;
    return 'No';
}

function describeDoors(ids) {
    const names = (ids || []).map(id => (allDoors.find(d => d.id === id) || {}).name).filter(Boolean);
    return names.length ? names.join(', ') : 'none';
}

// A dialog. *onSubmit* gets it on OK; when that throws, the message is shown and the dialog stays.
function showModal(title, bodyHtml, onSubmit, { ok = 'Save', danger = false } = {}) {
    const overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    overlay.innerHTML = `
        <form class="modal" role="dialog" aria-modal="true" aria-label="${escapeAttr(title)}" novalidate>
            <h1>${escapeHtml(title)}</h1>
            ${bodyHtml}
            <div class="modal-foot">
                <button type="button" id="modalCancel" class="btn">Cancel</button>
                <button type="submit" id="modalOk" class="btn primary${danger ? ' danger' : ''}">${escapeHtml(ok)}</button>
            </div>
        </form>`;
    const card = overlay.firstElementChild;
    const okButton = card.querySelector('#modalOk');
    const onKey = (e) => { if (e.key === 'Escape') close(); };
    function close() {
        overlay.remove();
        document.removeEventListener('keydown', onKey);
    }
    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    document.addEventListener('keydown', onKey);
    card.querySelector('#modalCancel').addEventListener('click', close);
    card.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (okButton.disabled) return;  // sent already, or waiting for a generated PIN
        if (await run(okButton, title, () => onSubmit(card))) close();
    });
    document.body.appendChild(overlay);
    (card.querySelector('input') || okButton).focus();
    return card;
}

// A PIN input with a generator next to it: pick a length, and the server
// fills in a PIN that no user has and nobody would guess first.
function pinField(id, label, placeholder) {
    const lengths = [4, 5, 6, 7, 8]
        .map(n => `<option value="${n}"${n === 6 ? ' selected' : ''}>${n} digits</option>`)
        .join('');
    return `
        <label class="field-label" for="${id}">${label}</label>
        <div class="pin-row">
            <input id="${id}" type="password" inputmode="numeric" pattern="[0-9]*" autocomplete="off" placeholder="${placeholder}">
            <select id="${id}_len" aria-label="PIN length">${lengths}</select>
            <button type="button" id="${id}_gen" class="btn">Generate</button>
        </div>
    `;
}

function bindPinGenerator(card, id) {
    const input = card.querySelector('#' + id);
    const save = card.querySelector('#modalOk');
    card.querySelector('#' + id + '_gen').addEventListener('click', async (e) => {
        save.disabled = true;  // saving waits for the PIN, so it can never send a half-filled field
        await run(e.target, 'Generate', async () => {
            input.value = (await api('/admin/generate-pin?length=' + card.querySelector('#' + id + '_len').value)).pin;
            input.type = 'text';  // the admin has to read it to pass it on
            input.focus();
        });
        save.disabled = false;
    });
}

// The PIN typed or generated; '' when left empty.
function readPin(card, id) {
    const pin = card.querySelector('#' + id).value.trim();
    if (pin && !/^\d{4,8}$/.test(pin)) throw new Error('a PIN is 4 to 8 digits');
    return pin;
}

// The doors a user may open: one box per configured door.
function doorFields(selected) {
    if (!allDoors.length) {
        return '<div class="field-label">May open</div><div class="hint">No doors are set up yet: add them on the app\'s configuration page.</div>';
    }
    const boxes = allDoors.map(d =>
        `<label><input type="checkbox" value="${escapeAttr(d.id)}"${selected.includes(d.id) ? ' checked' : ''}>${escapeHtml(d.name)}</label>`).join('');
    return `<div class="field-label">May open</div><div class="checks" id="um_doors">${boxes}</div>`;
}

function readDoors(card) {
    const doors = [...card.querySelectorAll('#um_doors input:checked')].map(box => box.value);
    if (allDoors.length && !doors.length) throw new Error('tick at least one door');
    return doors;
}

function openAddUser() {
    const card = showModal('Add user', `
        <label class="field-label" for="um_username">Name</label>
        <input id="um_username" class="wide" placeholder="letters, numbers, _-." autocomplete="off">
        ${pinField('um_pin', 'PIN (4-8 digits)', 'type one, or generate')}
        ${doorFields(allDoors.length === 1 ? [allDoors[0].id] : [])}
        ${accessFields(null)}
    `, async (card) => {
        const username = card.querySelector('#um_username').value.trim();
        const pin = readPin(card, 'um_pin');
        if (!/^[-_.A-Za-z0-9]{1,32}$/.test(username)) throw new Error('a name is 1 to 32 letters, numbers, _ - or .');
        if (!pin) throw new Error('a PIN is needed');
        await api('/admin/users', 'POST', { username, pin, active: true, access: readAccess(card), doors: readDoors(card) });
        showToast('User added');
        await loadUsers();
    });
    bindPinGenerator(card, 'um_pin');
    bindAccessFields(card, null);
}

function openEditUser(username) {
    const user = allUsers.find((u) => u.username === username) || {};
    const card = showModal('Edit ' + username, `
        ${pinField('um_newpin', 'New PIN (optional)', 'empty: keep the current one')}
        <div class="checks enabled-box"><label><input id="um_active" type="checkbox"${user.active ? ' checked' : ''}> Enabled</label></div>
        ${doorFields(user.doors || [])}
        ${accessFields(user.access)}
    `, async (card) => {
        const pin = readPin(card, 'um_newpin');
        const body = { access: readAccess(card), doors: readDoors(card), active: card.querySelector('#um_active').checked };
        if (pin) body.pin = pin;
        await api(userPath(username), 'PUT', body);
        showToast('User changed');
        await loadUsers();
    });
    bindPinGenerator(card, 'um_newpin');
    bindAccessFields(card, user.access);
}

// Access rules: full-time or guest, and when a PIN works.
// Dates and hours are the door's local time; the server checks them.
function accessFields(rules) {
    rules = rules || {};
    const guest = Boolean(rules.valid_until);
    return `
        <div class="access">
            <div class="field-label">Kind</div>
            <div class="checks">
                <label><input type="radio" name="ax_kind" value="full"${guest ? '' : ' checked'}> Full-time</label>
                <label><input type="radio" name="ax_kind" value="guest"${guest ? ' checked' : ''}> Guest</label>
            </div>
            <div id="ax_guest" class="guest-fields"${guest ? '' : ' hidden'}>
                <div class="access-row">
                    <div><label class="field-label" for="ax_from">From <span class="hint">(empty: straight away)</span></label>
                        <input id="ax_from" type="datetime-local" value="${escapeAttr(rules.valid_from || '')}"></div>
                    <div><label class="field-label" for="ax_until">Until</label>
                        <input id="ax_until" type="datetime-local" value="${escapeAttr(rules.valid_until || '')}"></div>
                </div>
                <div class="quick">Until the end of
                    <button type="button" class="btn small" data-days="1">today</button>
                    <button type="button" class="btn small" data-days="3">day 3</button>
                    <button type="button" class="btn small" data-days="7">day 7</button>
                </div>
                <label class="field-label" for="ax_uses">Uses <span class="hint">(empty: as many as needed)</span></label>
                <input id="ax_uses" type="number" min="1" max="1000" step="1" placeholder="as many as needed" value="${rules.uses || ''}">
                <div class="hint">One use is one visit: openings within 15 minutes count once (barrier, then door).
                    The guest is switched off when the end date passes or the uses run out.</div>
            </div>
            <div class="field-label">When <span class="hint">(no time windows: any time)</span></div>
            <div id="ax_rows"></div>
            <button type="button" id="ax_add_row" class="btn small">Add a time window</button>
            <div class="hint">Times are the door's local time. 22:00 to 06:00 runs overnight.</div>
        </div>`;
}

function scheduleRow(row) {
    const days = row.days || [0, 1, 2, 3, 4, 5, 6];
    const hours = row.hours || ['', ''];
    const boxes = DAY_NAMES.map((name, i) =>
        `<label><input type="checkbox" value="${i}"${days.includes(i) ? ' checked' : ''}>${name}</label>`).join('');
    const el = document.createElement('div');
    el.className = 'sched-row';
    el.innerHTML = `
        <div class="checks days">${boxes}</div>
        <div class="checks">
            <input class="h-from" type="time" value="${escapeAttr(hours[0])}" aria-label="From">
            <span>to</span>
            <input class="h-until" type="time" value="${escapeAttr(hours[1])}" aria-label="Until">
            <span class="hint">(empty: all day)</span>
            <button type="button" class="btn small row-remove">Remove</button>
        </div>`;
    el.querySelector('.row-remove').addEventListener('click', () => el.remove());
    return el;
}

function bindAccessFields(card, rules) {
    const rows = card.querySelector('#ax_rows');
    ((rules && rules.schedule) || []).forEach(row => rows.appendChild(scheduleRow(row)));
    card.querySelector('#ax_add_row').addEventListener('click', () => rows.appendChild(scheduleRow({})));
    const guestFields = card.querySelector('#ax_guest');
    card.querySelectorAll('input[name="ax_kind"]').forEach(radio =>
        radio.addEventListener('change', () => { guestFields.hidden = !card.querySelector('input[value="guest"]').checked; }));
    card.querySelectorAll('.quick .btn').forEach(btn => btn.addEventListener('click', () => {
        const end = new Date();
        end.setDate(end.getDate() + Number(btn.dataset.days) - 1);
        const pad = (n) => String(n).padStart(2, '0');
        card.querySelector('#ax_until').value =
            `${end.getFullYear()}-${pad(end.getMonth() + 1)}-${pad(end.getDate())}T23:59`;
    }));
}

function readAccess(card) {
    const value = (id) => card.querySelector('#' + id).value.trim();
    const fail = (message) => { throw new Error(message); };
    const schedule = [...card.querySelectorAll('.sched-row')].map(row => {
        const days = [...row.querySelectorAll('.days input:checked')].map(box => Number(box.value));
        const from = row.querySelector('.h-from').value;
        const until = row.querySelector('.h-until').value;
        if (!days.length) fail('pick at least one day in each time window');
        if (!from !== !until) fail('set both hours of a time window, or neither');
        return { days: days.length === 7 ? null : days, hours: from ? [from, until] : null };
    });
    const rules = { valid_from: null, valid_until: null, uses: null, schedule: schedule.length ? schedule : null };
    if (card.querySelector('input[name="ax_kind"]:checked').value === 'guest') {
        if (!value('ax_until')) fail('a guest needs an end date');
        rules.valid_from = value('ax_from') || null;
        rules.valid_until = value('ax_until');
        if (value('ax_uses')) {
            const uses = Number(value('ax_uses'));
            if (!Number.isInteger(uses) || uses < 1 || uses > 1000) fail('uses must be a whole number from 1 to 1000');
            rules.uses = uses;
        }
    }
    return Object.values(rules).some(v => v !== null) ? rules : null;
}

function describeDays(days) {
    if (!days) return 'every day';
    // Runs of three or more days read as a range: Mon-Fri.
    const parts = [];
    for (let i = 0; i < days.length; i++) {
        let j = i;
        while (j + 1 < days.length && days[j + 1] === days[j] + 1) j++;
        if (j - i >= 2) parts.push(DAY_NAMES[days[i]] + '-' + DAY_NAMES[days[j]]);
        else for (let k = i; k <= j; k++) parts.push(DAY_NAMES[days[k]]);
        i = j;
    }
    return parts.join(' ');
}

function describeAccess(rules, user) {
    const when = (s) => new Date(s).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
    const parts = [];
    if (rules && rules.valid_until) {
        parts.push('Guest' + (rules.valid_from ? ' from ' + when(rules.valid_from) : '') + ' until ' + when(rules.valid_until));
        if (rules.uses) parts.push(`${Math.min((user && user.visits) || 0, rules.uses)} of ${rules.uses} uses`);
    } else {
        parts.push('Full-time');
    }
    ((rules && rules.schedule) || []).forEach(row =>
        parts.push(describeDays(row.days) + ' ' + (row.hours ? row.hours.join('-') : 'all day')));
    return parts.join(' · ');
}

// ---------------------------------------------------------------------------
// Statistics: plain elements sized in percent, so no chart library
// ---------------------------------------------------------------------------
async function loadStats() {
    await run(null, 'Loading the statistics', async () => {
        const stats = await api('/admin/stats');
        byId('statDays').textContent = stats.days;
        byId('statOpened').textContent = stats.opened;
        byId('statToday').textContent = stats.opened_today;
        byId('statRefused').textContent = stats.refused;
        byId('statFailed').textContent = stats.failed;
        const date = (day, options) => new Date(day + 'T12:00').toLocaleDateString([], options);
        const last = stats.by_day.length - 1;
        columnChart(byId('chartDay'), 'Day', stats.by_day.map(({ day, count }, i) => ({
            label: date(day, { weekday: 'short', day: 'numeric', month: 'short' }),
            tick: (last - i) % 7 === 0 ? date(day, { day: 'numeric', month: 'short' }) : '',
            count,
        })));
        const hour = (h) => String(h).padStart(2, '0') + ':00';
        columnChart(byId('chartHour'), 'Hour', stats.by_hour.map((count, h) => ({
            label: `${hour(h)} to ${hour((h + 1) % 24)}`,
            tick: h % 6 === 0 ? hour(h) : '',
            count,
        })));
        barList(byId('chartUser'), stats.by_user);
        barList(byId('chartDoor'), stats.by_door);
    });
}

// The first of 2, 4, 6, 8, 10, 20, 40, ... that holds *count*, so its half is a whole number too.
function axisTop(count) {
    for (let unit = 1; ; unit *= 10) {
        const top = [2, 4, 6, 8, 10].find(step => step * unit >= count);
        if (top) return top * unit;
    }
}

// Columns over time; *rows* are {label, tick, count}. Pointing at one tells its count, and a table has them all.
function columnChart(el, unit, rows) {
    const top = axisTop(Math.max(...rows.map(row => row.count)));
    const gridlines = [0, top / 2, top].map(n => `<div class="gridline" style="bottom:${100 * n / top}%"><span>${n}</span></div>`);
    const columns = rows.map(row => `
        <div class="column" data-tip="${escapeAttr(row.label)}: ${row.count}">
            <i style="height:${100 * row.count / top}%"></i>${row.tick && `<span>${escapeHtml(row.tick)}</span>`}
        </div>`);
    const cells = rows.map(row => `<tr><td>${escapeHtml(row.label)}</td><td>${row.count}</td></tr>`);
    const open = Boolean(el.querySelector('details[open]'));
    el.innerHTML = `
        <div class="plot" aria-hidden="true">${gridlines.join('')}<div class="columns">${columns.join('')}</div></div>
        <details class="as-table"${open ? ' open' : ''}><summary>Show as a table</summary>
            <div><table class="data-table"><thead><tr><th>${unit}</th><th>Openings</th></tr></thead><tbody>${cells.join('')}</tbody></table></div>
        </details>`;
}

// Bars with their name and count beside them; *rows* are {name, count}, the largest first.
function barList(el, rows) {
    const most = Math.max(...rows.map(row => row.count));
    el.innerHTML = rows.length ? `<dl class="bars">${rows.map(row => `
        <dt title="${escapeAttr(row.name)}">${escapeHtml(row.name)}</dt>
        <dd><i style="width:${100 * row.count / most}%"></i>${row.count}</dd>`).join('')}</dl>`
        : '<p class="hint">No openings yet</p>';
}

function showTip(event) {
    const column = event.target.closest('.column');
    let tip = document.querySelector('.tip');
    if (!column) {
        if (tip) tip.remove();
        return;
    }
    if (!tip) {
        tip = document.createElement('div');
        tip.className = 'tip';
        document.body.appendChild(tip);
    }
    tip.textContent = column.dataset.tip;
    const half = tip.offsetWidth / 2 + 4;  // keeps it inside the window at both edges
    tip.style.left = Math.min(Math.max(event.clientX, half), window.innerWidth - half) + 'px';
    tip.style.top = event.clientY + 'px';
}

// ---------------------------------------------------------------------------
// Tabs, toasts, start
// ---------------------------------------------------------------------------
const TABS = { logs: loadLogs, users: loadUsers, stats: loadStats };

function switchTab(tab) {
    document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.toggle('active', btn.dataset.tab === tab));
    Object.keys(TABS).forEach(name => { byId(name + 'Tab').hidden = name !== tab; });
    TABS[tab]();
}

function showToast(message, type = 'success') {
    const toast = document.createElement('div');
    toast.className = 'toast ' + type;
    toast.textContent = message;
    byId('toast-container').appendChild(toast);
    setTimeout(() => toast.classList.add('show'), 10);
    setTimeout(() => toast.remove(), TOAST_MS);
}

function start() {
    if (byId('loginForm')) {
        byId('loginForm').addEventListener('submit', login);
        return;
    }
    if (byId('logoutBtn')) byId('logoutBtn').addEventListener('click', logout);  // absent without a password login
    document.querySelectorAll('.tab-btn').forEach(btn => btn.addEventListener('click', () => switchTab(btn.dataset.tab)));
    ['sortBy', 'filterUser', 'filterStatus'].forEach(id => byId(id).addEventListener('change', renderLogs));
    byId('compactToggle').addEventListener('change', (e) => setCompact(e.target.checked));
    byId('refreshLogsBtn').addEventListener('click', loadLogs);
    byId('btnClearAll').addEventListener('click', openClearLog);
    byId('addUserBtn').addEventListener('click', openAddUser);
    byId('usersTableBody').addEventListener('click', onUserAction);
    ['pointermove', 'pointerdown', 'pointerout'].forEach(type => byId('statsTab').addEventListener(type,
        (e) => showTip(type === 'pointerout' ? { target: e.relatedTarget || document.body, clientX: e.clientX, clientY: e.clientY } : e)));
    setCompact(storedCompact());
    showTimeLeft();
    loadLogs();
    loadUsers();
}

start();
