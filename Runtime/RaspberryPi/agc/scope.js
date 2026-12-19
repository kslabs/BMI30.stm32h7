function detectorNoiseHtml(det,channel,index,running){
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
    if (v<0.5) return '&lt;1x';
    return (v>=1e5 ? v.toExponential(1) : Math.round(v))+'x';
  }
  const values=[Number.isFinite(k)?'×'+k.toFixed(3):'—',level(n/(k*k)),level(n),ratio(sn)];
  return '<i class="det-noise-label">K/n₁/n/SN</i>'+values.map(value=>
    '<i class="det-noise-num">'+value+'</i>').join('<i class="det-noise-sep">/</i>');
}
function detectorNoiseDescription(det){
  const seconds=Number((det.settings||{}).noise_window_s);
  return ['K = '+scopeUiText('Confirmed gain'),
    'n₁ (×1) = n / K²',
    seconds>0 ? 'n (noise) — noise estimate: max(mean, P95) over '+seconds+' s. P95 is the 95th percentile of measurement history.' :
      'n = '+scopeUiText('max(mean, P95) — 95th percentile'),
    'p (peak) — signal peak in the current frame.',
    'SN — current p / n ratio.'].join('\n');
}
