function detectorNoiseValues(det,channel,index,running){
  // gain and input_level belong to the previous AGC observation. A step
  // may already have been acknowledged since that observation.
  const item=(det.agc||{})[channel]||{}, code=item.confirmed_code;
  const k=Number.isInteger(code)&&code>=0&&code<=256 ? (1+50*(256-code)/256)/15 : NaN;
  const ch=(det.channels||{})[channel]||{};
  const noise=detectorRawValue(det['noise_avg'+index]??ch.noise_avg);
  const n=running&&ch.enabled!==false&&noise>0 ? noise : NaN;
  const sn=detectorRawValue(det['lvl'+index])/n;
  function level(v){
    if (!Number.isFinite(v)) return '—';
    return v>=1e12 ? v.toExponential(5) : detectorLevelNumber(v);
  }
  function ratio(v){
    if (!Number.isFinite(v)||v<=0) return '—';
    if (v<0.5) return '<1x';
    return (v>=1e5 ? v.toExponential(1) : Math.round(v))+'x';
  }
  return [Number.isFinite(k)?'×'+k.toFixed(3):'—',level(n/(k*k)),level(n),ratio(sn)];
}
const detectorNoiseTips=[
  'K — current gain.',
  'n₁ — estimated noise at unity gain (×1).',
  'n — noise after amplification, including P95.',
  'SN — ratio of the signal peak to the noise level.'
];
function renderDetectorNoise(row,values,description){
  if (!row) return;
  // Keep the hover target alive while new detector frames arrive.
  if (!row.firstElementChild){
    function cell(kind,text){
      const el=document.createElement('i');
      el.className='det-noise-'+kind;
      el.textContent=text;
      row.appendChild(el);
      return el;
    }
    cell('label','K/n₁/n/SN');
    detectorNoiseTips.forEach((tip,index)=>{
      if (index) cell('sep','/');
      setTooltip(cell('num',''),tip);
    });
  }
  setTooltip(row.firstElementChild,description);
  const cells=row.getElementsByClassName('det-noise-num');
  values.forEach((value,index)=>setElText(cells[index],value));
}
function detectorNoiseDescription(det){
  const seconds=Number((det.settings||{}).noise_window_s);
  const details=detectorNoiseTips.concat('n₁ = n / K²');
  if (seconds>0) details.push('n (noise) — noise estimate: max(mean, P95) over '+seconds+' s. P95 is the 95th percentile of measurement history.');
  return details.join('\n');
}
