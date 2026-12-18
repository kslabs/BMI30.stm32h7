(function () {
  const box = document.getElementById('digital-pot');
  if (!box) return;
  const panel = document.getElementById('panel-operation');
  const auto = box.querySelector('[data-pot-auto]');
  const note = box.querySelector('[data-pot-auto-note]');
  const message = box.querySelector('[data-pot-status]');
  const rows = Array.from(box.querySelectorAll('[data-pot-channel]'), el => ({
    channel: Number(el.dataset.potChannel),
    input: el.querySelector('[data-pot-range]'),
    preview: el.querySelector('[data-pot-preview]'),
    confirmed: el.querySelector('[data-pot-confirmed]'),
    code: el.querySelector('[data-pot-code]'),
    editing: false
  }));
  let state = null, known = false, writing = false, reading = false, seq = 0;
  let status = '', error = false;
  function tr(key) { return window.BMI30I18n ? window.BMI30I18n.t(key) : key; }
  function setStatus(key, failed) {
    status = key;
    error = !!failed;
    message.textContent = key ? tr(key) : '';
    message.classList.toggle('is-error', error);
  }
  function valid(code) { return Number.isInteger(code) && code >= 0 && code <= 256; }
  function resistance(code) {
    const number = new Intl.NumberFormat(document.documentElement.lang || 'en', {maximumFractionDigits: 2});
    return number.format((256 - code) * 50 / 256) + ' ' + tr('kΩ');
  }
  function showPreview(row, code) {
    row.preview.textContent = valid(code) ? resistance(code) : '—';
    row.input.setAttribute('aria-valuetext', valid(code) ? resistance(code) + ' · W' + row.channel + ' = ' + code : '—');
  }
  function paint() {
    box.hidden = !known;
    const ready = state && state.available === true && Array.isArray(state.channels) &&
      state.channels.length === 2 && state.channels.every(valid);
    auto.checked = !!(state && state.auto_requested);
    auto.disabled = !ready || writing;
    note.hidden = !auto.checked;
    rows.forEach(row => {
      const code = state && state.channels && state.channels[row.channel];
      row.confirmed.textContent = valid(code) ? resistance(code) : '—';
      row.code.textContent = valid(code) ? String(code) : '—';
      row.input.disabled = !ready || writing;
      if (!row.editing) {
        if (valid(code)) row.input.value = String(256 - code);
        showPreview(row, code);
      }
    });
  }
  async function request(params) {
    const write = params !== null;
    if (writing || (!write && (reading || rows.some(row => row.editing)))) return;
    const id = ++seq;
    if (write) { writing = true; setStatus('Waiting for device readback…', false); }
    else reading = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    let reread = false;
    try {
      const options = {cache: 'no-store', credentials: 'same-origin', signal: controller.signal};
      if (write) {
        options.method = 'POST';
        options.headers = {'Content-Type':'application/json', 'X-BMI30-Digital-Pot':'1'};
        const command = Object.assign({}, params);
        if (state && state.stm32_uid96) command.stm32_uid96 = state.stm32_uid96;
        options.body = JSON.stringify(command);
        rows.forEach(row => {row.input.disabled=true;});
        auto.disabled=true;
      }
      const response = await fetch('api/digital-pot', options);
      if (!response.ok) throw Error();
      const result = await response.json();
      if (id !== seq) return;
      const actual = write ? result.digital_pot : result;
      if (!actual || (write && !result.ok)) throw Error();
      if (actual.supported === false) known = false;
      if (actual.supported === true) known = true;
      state = actual;
      const matched = !write || (params.channel === undefined ?
        actual.auto_requested === params.auto_requested :
        actual.available === true && actual.channels && actual.channels[params.channel] === params.value);
      if (!matched) setStatus('Change was not confirmed.', true);
      else if (!actual.available && known) setStatus('Device readback unavailable.', true);
      else if (write || !error || status === 'Device readback unavailable.') setStatus('', false);
    } catch (e) {
      if (id !== seq) return;
      state = state && {supported: state.supported, auto_requested: state.auto_requested, available: false, channels: [null, null]};
      setStatus(write ? 'Change was not confirmed.' : 'Device readback unavailable.', true);
      reread = write;
    } finally {
      clearTimeout(timeout);
      if (write) writing = false; else reading = false;
      if (id === seq) {
        rows.forEach(row => {if (write) row.editing=false;});
        paint();
        if (reread) setTimeout(() => request(null), 150);
      }
    }
  }
  rows.forEach(row => {
    row.input.addEventListener('pointerdown', () => { row.editing=true; });
    row.input.addEventListener('input', () => { row.editing=true; showPreview(row, 256 - Number(row.input.value)); });
    row.input.addEventListener('change', () => {
      const value = 256 - Number(row.input.value);
      row.editing=false;
      if (valid(value)) request({channel: row.channel, value: value});
    });
    function finish() { row.editing=false; if (!writing) paint(); }
    row.input.addEventListener('pointerup', () => setTimeout(finish,0));
    row.input.addEventListener('pointercancel', finish);
    row.input.addEventListener('blur', () => { row.editing=false; });
  });
  auto.addEventListener('change', () => request({auto_requested: auto.checked}));
  function visibleRead() { if (!document.hidden && panel.classList.contains('is-active')) request(null); }
  document.querySelector('[data-panel="operation"]').addEventListener('click', () => request(null));
  document.addEventListener('visibilitychange', visibleRead);
  window.addEventListener('bmi30-language-change', () => { paint(); setStatus(status,error); });
  setTimeout(visibleRead,200);
  setInterval(visibleRead,6000);
}());
