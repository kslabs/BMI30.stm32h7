window.addEventListener('load',async () => {
  const result=document.getElementById('result');
  const box=document.getElementById('digital-pot');
  const button=document.querySelector('[data-panel="operation"]');
  const auto=box.querySelector('[data-pot-auto]');
  const note=box.querySelector('[data-pot-auto-note]');
  const status=box.querySelector('[data-pot-status]');
  const hi=box.querySelector('[data-pot-channel="1"]');
  const lo=box.querySelector('[data-pot-channel="0"]');
  const ctl=row=>row.querySelector('input');
  const code=row=>row.querySelector('[data-pot-code]').textContent;
  const changes=[];
  let state={supported:false,available:false,auto_requested:false,auto_active:false,channels:[null,null]};
  let reject=false, mismatch=false;
  const actualFetch=window.fetch;
  window.fetch=async (url,options)=>{
    if (url!=='api/digital-pot') return actualFetch(url,options);
    if (!options.method) return {ok:true,json:async()=>structuredClone(state)};
    if (options.headers['X-BMI30-Digital-Pot']!=='1') throw Error('missing write guard');
    const body=JSON.parse(options.body);changes.push(body);
    if (reject) return {ok:false,status:409};
    if (Object.hasOwn(body,'channel')) { if (!mismatch) state.channels[body.channel]=body.value; }
    else state.auto_requested=body.auto_requested;
    return {ok:true,json:async()=>({ok:true,digital_pot:structuredClone(state)})};
  };
  const wait=(ms=0)=>new Promise(resolve=>setTimeout(resolve,ms));
  const insist=(ok,message)=>{if(!ok) throw Error(message);};
  async function choose(row,value) {
    ctl(row).value=value;ctl(row).dispatchEvent(new Event('input'));
    ctl(row).dispatchEvent(new Event('change'));await wait();
  }
  try {
    button.click();await wait();
    insist(box.hidden && !changes.length,'unsupported hardware or GET wrote a value');
    state={supported:true,available:true,auto_requested:false,auto_active:false,channels:[179,42],stm32_uid96:'37343830353251100028000D'};
    button.click();await wait();
    insist(!box.hidden && !auto.checked && note.hidden,'initial mode');
    insist(code(hi)==='42' && code(lo)==='179','physical channel order');
    insist(ctl(lo).getAttribute('aria-valuetext').includes('15.04 kΩ'),'nominal conversion');
    insist(ctl(hi).labels[0].textContent.includes('Upper channel') && ctl(lo).labels[0].textContent.includes('Lower channel'),'accessible names');
    ctl(hi).value=0;ctl(hi).dispatchEvent(new Event('input'));
    insist(!changes.length && code(hi)==='42' && hi.querySelector('[data-pot-preview]').textContent==='0 kΩ','preview faked a readback');
    await choose(hi,0);await choose(lo,256);
    insist(changes[0].channel===1 && changes[0].value===256 && changes[1].channel===0 && changes[1].value===0 &&
      changes[0].stm32_uid96===state.stm32_uid96,'endpoints and device identity');
    insist(code(hi)==='256' && code(lo)==='0' && ctl(lo).getAttribute('aria-valuetext').includes('50 kΩ'),'confirmed endpoints');
    auto.click();await wait();
    insist(changes[2].auto_requested===true && auto.checked && !note.hidden && !ctl(hi).disabled,'reserving auto disabled manual');
    await choose(lo,77);
    insist(code(lo)==='179','manual use while auto requested');
    await window.BMI30I18n.setLanguage('ru');await wait();
    insist(box.textContent.includes('Цифровой потенциометр') && lo.textContent.includes('Нижний канал') &&
      lo.querySelector('[data-pot-confirmed]').textContent==='15,04 кОм','Russian localization');
    mismatch=true;await choose(hi,40);
    insist(code(hi)==='256' && status.textContent.includes('не подтвердил'),'mismatched readback was shown as successful');
    mismatch=false;reject=true;await choose(lo,20);
    insist(code(lo)==='—' && ctl(lo).disabled && status.textContent.includes('не подтвердил'),'failed read or write');
    reject=false;await wait(250);
    insist(code(lo)==='179' && !ctl(lo).disabled,'recovery read');
    auto.click();await wait();
    insist(!changes.at(-1).auto_requested && !auto.checked && note.hidden,'turn off auto');
    result.textContent='passed';
  } catch(e) {result.textContent='FAIL '+e.message;}
});
