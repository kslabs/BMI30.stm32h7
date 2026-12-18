function detectorNoiseHtml(data){
  const item=data||{};
  function level(v){
    if (!Number.isFinite(v) || v<0) return '—';
    return v>=1e12 ? v.toExponential(5) : detectorLevelNumber(v);
  }
  const k=Number.isFinite(item.gain)&&item.gain>0 ? '×'+item.gain.toFixed(3) : '—';
  return '<i class="det-noise-label">n*</i><i class="det-noise-num">'+level(item.target)+
    '</i><i class="det-noise-label">n/K</i><i class="det-noise-num">'+level(item.input_level)+
    '</i><i class="det-noise-num">'+k+'</i>';
}
function detectorNoiseDescription(){
  return 'n* = Target n\nn/K = Input level\nK = Confirmed gain';
}
