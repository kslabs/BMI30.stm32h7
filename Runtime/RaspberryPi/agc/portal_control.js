(function () {
  const box = document.getElementById('digital-pot');
  if (!box) return;
  const panel = document.getElementById('panel-operation');
  const auto = box.querySelector('[data-pot-auto]');
  const period = box.querySelector('[data-agc-period]');
  const note = box.querySelector('[data-pot-auto-note]');
  const message = box.querySelector('[data-pot-status]');
  const rows = Array.from(box.querySelectorAll('[data-pot-channel]'), el => ({
    channel: Number(el.dataset.potChannel),
    name: el.dataset.potChannel === '1' ? 'upper' : 'lower',
    target: box.querySelector('#agc-target-' + el.dataset.potChannel),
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
  function gain(code) {
    const number = new Intl.NumberFormat(document.documentElement.lang || 'en', {minimumFractionDigits: 3, maximumFractionDigits: 3});
    return '×' + number.format((1 + (256 - code) * 50 / 256) / 15);
  }
  function showPreview(row, code) {
    row.preview.textContent = valid(code) ? gain(code) : '—';
    row.input.setAttribute('aria-valuetext', valid(code) ? gain(code) + ' · W' + row.channel + ' = ' + code : '—');
  }
  function paint() {
    box.hidden = !known;
    const ready = state?.supported === true && state.available === true && Array.isArray(state.channels) &&
      state.channels.length === 2 && state.channels.every(valid);
    auto.checked = !!(state && state.auto_requested);
    const complete = rows.every(row => Number.isSafeInteger(state?.targets?.[row.name]));
    auto.disabled = !ready || writing || (!auto.checked && (!state.phase_safe || !complete));
    period.disabled = !ready || writing || !state.phase_safe;
    if (document.activeElement !== period) period.value = state?.period_s ?? '';
    const hint = !ready || !state.phase_safe ? '' :
      !complete ? 'Set both targets to enable AGC.' :
      auto.checked && !state.auto_active ? 'AGC stopped. Switch it off and on to retry.' : '';
    note.hidden = !hint;
    note.textContent = hint ? tr(hint) : '';
    rows.forEach(row => {
      const code = state && state.channels && state.channels[row.channel];
      row.confirmed.textContent = valid(code) ? gain(code) : '—';
      row.code.textContent = valid(code) ? String(code) : '—';
      row.input.disabled = !ready || writing || auto.checked;
      row.target.disabled = !ready || writing;
      if (document.activeElement !== row.target) row.target.value = state?.targets?.[row.name] ?? '';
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
        rows.forEach(row => {row.input.disabled=true;row.target.disabled=true;});
        auto.disabled=period.disabled=true;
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
      const matched = !write || (params.antenna ? actual.targets?.[params.antenna] === params.target :
        params.period_s !== undefined ? actual.period_s === params.period_s :
        params.channel === undefined ?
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
    row.target.addEventListener('change', () => {
      const target = row.target.valueAsNumber;
      if (!Number.isSafeInteger(target) || target <= 0) {
        row.target.value = state?.targets?.[row.name] ?? '';
        setStatus('Change was not confirmed.', true);
        return;
      }
      request({antenna: row.name, target});
    });
    row.target.addEventListener('keydown', e => { if (e.key === 'Enter') {e.preventDefault();row.target.blur();} });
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
  period.addEventListener('change', () => {
    if (!Number.isInteger(period.valueAsNumber) || !period.validity.valid) {
      period.value = state?.period_s ?? '';
      setStatus('Change was not confirmed.', true);
      return;
    }
    request({period_s: period.valueAsNumber});
  });
  period.addEventListener('keydown', e => { if (e.key === 'Enter') {e.preventDefault();period.blur();} });
  function visibleRead() { if (!document.hidden && document.activeElement !== period && !rows.some(r => r.target === document.activeElement) && panel.classList.contains('is-active')) request(null); }
  document.querySelector('[data-panel="operation"]').addEventListener('click', () => request(null));
  document.addEventListener('visibilitychange', visibleRead);
  window.addEventListener('bmi30-language-change', () => { paint(); setStatus(status,error); });
  setTimeout(visibleRead,200);
  setInterval(visibleRead,6000);
}());
