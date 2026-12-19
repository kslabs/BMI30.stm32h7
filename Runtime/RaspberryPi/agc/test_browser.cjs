// Run from the repository root with Node, Playwright and a local Chrome installation.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
const vm=require('node:vm');
const data=JSON.parse(execFileSync(process.env.PYTHON || 'python',['-B','-c',String.raw`
import ast, gzip, json, re, sys
from pathlib import Path
sys.stdout.reconfigure(encoding='utf-8')
p=Path("Runtime/RaspberryPi/host/bmi30_split_bundles/2026-12-19-151600-agc/project")
s=(p/"hotspot_info_server.py").read_text(encoding="utf-8")
def literal(text, name):
    return ast.literal_eval(re.search("^"+name+" = (.*)$",text,re.M)[1])
assets=literal(s,"LANGUAGE_FILES")
tag=literal(s,"BMI30_I18N_BOOTSTRAP")
style=re.search(r'<style>\s*:root\{\{.*?</style>',s[s.index('<title>BMI30 - Management Portal</title>'):],re.S)[0]
section=re.search(r'<section id="digital-pot".*?</section>',s,re.S)[0]
script=re.search(r"\(function \(\) \{\{\s+const box = document.getElementById\('digital-pot'\).*?\}\}\(\)\);",s,re.S)[0]
html=literal((p/'host/BMI30.001.py.2026-11-06-111748').read_text(encoding='utf-8'),"SERVICE_HTML")
print(json.dumps(dict(section=section,tag=tag,style=style.format(),script=script.replace("{{","{").replace("}}","}"),html=html,
    assets={k:gzip.decompress(v).decode() for k,v in assets.items()})))
`],{maxBuffer:20e6}));
async function checkTargetRow(page,lang) {
  const section=page.locator('#digital-pot');
  const target=lang==='ru'?'Целевой уровень n':'Target n';
  for(const width of [320,375,1280]){
    await page.setViewportSize({width,height:720});
    const label=await section.locator('[data-pot-auto]').evaluate(el=>el.labels[0].innerText);
    assert.match(label,lang==='ru'?/АРУ/:/AGC|Automatic gain control/);
    for(const [id,channel] of [[1,'Upper|Верх|ADC1'],[0,'Lower|Ниж|ADC2']]){
      const name=new RegExp('(?=.*'+target+')(?=.*(?:'+channel+'))','i');
      const input=section.getByRole('spinbutton',{name});
      assert.equal(await input.getAttribute('id'),'agc-target-'+id);
    }
    const row=await section.evaluate(el=>{
      const rect=el.getBoundingClientRect();
      const fields=['[data-pot-auto]','#agc-target-1','#agc-target-0'].map(selector=>{
        const {left,right,top,bottom}=el.querySelector(selector).getBoundingClientRect();
        return {left,right,top,bottom};
      });
      return {fields,left:rect.left,right:rect.right,overflow:el.scrollWidth-el.clientWidth};
    });
    const diagnostic=JSON.stringify({lang,width,row});
    const {fields}=row;
    assert.ok(row.left>=0 && row.right<=width+1 && row.overflow<2,diagnostic);
    assert.ok(fields.every(({left,right},i)=>right>left && left>=row.left-1 && right<=row.right+1 &&
      (!i || left>=fields[i-1].right-1)),diagnostic);
    assert.ok(Math.max(...fields.map(f=>f.top))<Math.min(...fields.map(f=>f.bottom)),diagnostic);
  }
}
(async()=>{
  for(const [,js] of data.html.matchAll(/<script>([\s\S]*?)<\/script>/gi)) new vm.Script(js);
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const page=await browser.newPage({viewport:{width:375,height:720}});
    page.setDefaultTimeout(4000);
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    const state={channels:[256,179],targets:{},period_s:2,supported:true,available:true,
      phase_safe:true,auto_requested:false,auto_active:false,stm32_uid96:'A'.repeat(24)};
    const writes=[];
    await page.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url()),name=url.pathname.split('/').pop();
      if(name in data.assets) return route.fulfill({body:data.assets[name],contentType:name.endsWith('js')?'application/javascript':'application/json'});
      if(name==='digital-pot') {
        if(req.method()==='POST'){
          const body=req.postDataJSON();
          writes.push(body);
          if(body.antenna)state.targets[body.antenna]=body.target;
          if('period_s' in body)state.period_s=body.period_s;
          if('auto_requested' in body)state.auto_active=state.auto_requested=body.auto_requested;
          return route.fulfill({json:{ok:true,digital_pot:state}});
        }
        return route.fulfill({json:state});
      }
      if(name==='scope')return route.fulfill({body:data.html,contentType:'text/html; charset=utf-8'});
      if(name==='status')return route.fulfill({json:{mode:{selected:6},detector:{
        active:true,enabled:true,settings:{noise_window_s:2},lvl0:81120,lvl1:1250,
        noise_avg0:27040,noise_avg1:100,noise_ref0:11,noise_mean0:22,
        agc:{upper:{confirmed_code:128,target:1200,input_level:842,gain:1.06927,mean:15},
             lower:{confirmed_code:256,target:750,input_level:11250,gain:1/15}}}}});
      if(name!=='')return route.fulfill({json:{}});
      return route.fulfill({contentType:'text/html; charset=utf-8',body:
        '<!doctype html><html lang="en"><head>'+data.style+data.tag+'</head><body><main class="panel">'+
        '<button data-panel="operation"></button><section id="panel-operation" class="portal-panel is-active">'+
        '<form class="config-form operation-config-form">'+data.section+'</form></section></main>'+
        '<script>'+data.script+'</script></body></html>'});
    });
    await page.goto('http://agc.test/');
    await page.waitForSelector('#digital-pot:not([hidden])');
    const auto=page.locator('[data-pot-auto]');
    assert.equal(await auto.isEnabled(),false);
    assert.deepEqual(await page.locator('[data-pot-confirmed]').allTextContents(),['×1.069','×0.067']);
    for (const [id,value] of [[1,'1200'],[0,'750']]){
      const target=page.locator('#agc-target-'+id);
      await target.fill(value);
      await target.press('Enter');
      await page.waitForFunction(()=>!document.querySelector('[data-agc-target]').disabled);
    }
    await auto.check();
    await page.waitForFunction(()=>!document.querySelector('[data-pot-auto]').disabled);
    assert.deepEqual(state.targets,{upper:1200,lower:750});
    assert.ok(state.auto_active && writes.every(x=>x.stm32_uid96===state.stm32_uid96));
    assert.ok(await page.locator('[data-pot-range]').first().isDisabled());
    await checkTargetRow(page,'en');
    await page.evaluate(()=>window.BMI30I18n.setLanguage('ru'));
    await page.waitForFunction(()=>document.querySelector('#digital-pot').innerText.includes('АРУ'));
    await checkTargetRow(page,'ru');
    const period=page.getByRole('spinbutton',{name:'Период АРУ, с'});
    assert.equal(await period.inputValue(),'2');
    for (const [value,expected] of [['0',2],['61',2],['1.5',2],['4',4]]) {
      await period.fill(value);
      await period.press('Enter');
      await page.waitForFunction(()=>!document.querySelector('[data-agc-period]').disabled);
      assert.equal(await period.inputValue(),String(expected));
      assert.equal(state.period_s,expected);
    }
    assert.ok(state.auto_active);
    assert.deepEqual(writes.at(-1),{period_s:4,stm32_uid96:state.stm32_uid96});
    await auto.uncheck();
    await page.waitForFunction(()=>!document.querySelector('[data-pot-range]').disabled);
    assert.equal(state.auto_active,false);
    // Both targets are saved. An older STM32 must still allow manual adjustment only.
    const refresh=()=>page.evaluate(()=>document.querySelector('[data-panel="operation"]').click());
    assert.ok(await auto.isEnabled());
    state.phase_safe=false;
    await refresh();
    await page.waitForFunction(()=>document.querySelector('[data-pot-auto]').disabled);
    assert.equal(await page.locator('[data-pot-range]:enabled').count(),2);
    assert.doesNotMatch(await page.locator('#digital-pot').innerText(),/STM32|1\.2\.66/);
    // A non-1.1 PCB has no digital potentiometer section.
    Object.assign(state,{supported:false,available:false,channels:[null,null]});
    await refresh();
    await page.locator('#digital-pot').waitFor({state:'hidden'});
    assert.equal(writes.length,5);
    await page.goto('http://agc.test/scope');
    await page.waitForFunction(()=>typeof detectorNoiseValues==='function');
    await page.waitForFunction(()=>document.querySelector('#detUpperNoise')?.textContent.includes('27040'));
    const readout=await page.locator('#detUpperNoise .det-noise-num').allTextContents();
    assert.deepEqual(readout,['×1.733','9000','27040','3x']);
    assert.deepEqual(await page.locator('#detLowerNoise .det-noise-num').allTextContents(),['×0.067','22500','100','13x']);
    const upper=page.locator('#detUpperNoise'),lower=page.locator('#detLowerNoise');
    const tipTexts=row=>row.locator('.det-noise-num').evaluateAll(nodes=>nodes.map(el=>el.dataset.tooltip));
    const ru=[
      'K — текущий коэффициент усиления.',
      'n₁ — расчётный уровень шума при усилении ×1.',
      'n — уровень шума после усиления с учётом P95.',
      'SN — отношение пика сигнала к уровню шума, в разах.'
    ];
    const languages=await page.evaluate(()=>window.BMI30I18n.languages);
    for (const lang of languages) {
      await page.evaluate(code=>window.BMI30I18n.setLanguage(code,false),lang);
      const tips=await tipTexts(upper);
      assert.equal(new Set(tips).size,4);
      assert.deepEqual(tips,await tipTexts(lower));
      assert.ok(tips.every(t=>t&&!t.includes('\n')));
      if(lang==='ru') assert.deepEqual(tips,ru);
      if(lang!=='en') assert.ok(await page.evaluate(tips=>tips.every((t,i)=>t!==detectorNoiseTips[i]),tips),lang);
      for (const row of [upper,lower]) {
        assert.equal(await row.getAttribute('data-tooltip'),null);
        assert.equal(await row.locator('.det-noise-sep[data-tooltip]').count(),0);
        const summary=await row.locator('.det-noise-label').getAttribute('data-tooltip');
        assert.ok(tips.every(t=>summary.includes(t)),summary);
      }
    }
    await page.evaluate(()=>window.BMI30I18n.setLanguage('ru',false));
    const tooltip=await upper.locator('.det-noise-label').getAttribute('data-tooltip');
    assert.match(tooltip,/n₁ .*n \/ K²/);
    assert.match(tooltip,/P95/);
    assert.match(tooltip,/2 (с|s)\./);
    const cases=await page.evaluate(()=>{
      const sample=(code,n,peak,running=true)=>{
        const el=document.createElement('span');
        const values=detectorNoiseValues({agc:{upper:{confirmed_code:code,gain:3}},noise_avg0:n,lvl0:peak},'upper',0,running);
        renderDetectorNoise(el,values,'Summary');
        return Array.from(el.querySelectorAll('.det-noise-num'),e=>e.textContent);
      };
      return [sample(null,100,12),sample(0,100,50,false),sample(257,0,1),sample(0,11.56,6)];
    });
    assert.deepEqual(cases,[['—','—','100','<1x'],['×3.400','—','—','—'],['—','—','—','—'],['×3.400','1','12','1x']]);
    for(const width of [320,375,640,768,1280]){
      await page.setViewportSize({width,height:720});
      const box=await page.locator('#detUpperNoise').boundingBox();
      const bounds=await page.locator('#detUpperNoise i').evaluateAll(nodes=>nodes.map(el=>{
        const r=el.getBoundingClientRect();
        return [r.left,r.right,el.scrollWidth-el.clientWidth];
      }));
      assert.ok(bounds.every(([l,r,overflow],i)=>l>=0 && r<=width && overflow<2 && (!i||l>=bounds[i-1][1]-1)),JSON.stringify(bounds));
      assert.ok(box && box.x>=0 && box.x+box.width<=width+1,JSON.stringify(box));
    }
    // Hover a changing value for longer than the real tooltip delay.
    const timer=await page.evaluate(()=>setInterval(()=>{
      const det=lastStatus.detector;
      renderDetector({...det,noise_avg0:27040+Date.now()%500});
    },100));
    try {
      const visible=page.locator('.custom-tooltip.visible');
      for(const [row,index] of [[upper,2],[upper,3],[lower,0],[lower,1]]){
        const cell=row.locator('.det-noise-num').nth(index);
        await cell.hover();
        await visible.waitFor();
        assert.equal(await visible.textContent(),ru[index]);
      }
      await lower.locator('.det-noise-label').hover();
      await visible.waitFor();
      const summary=await visible.textContent();
      assert.ok(ru.every(t=>summary.includes(t)),summary);
      await lower.locator('.det-noise-sep').first().hover();
      await visible.waitFor({state:'hidden'});
    } finally {await page.evaluate(id=>clearInterval(id),timer);}
    assert.deepEqual(errors,[]);
    console.log("Portal EN/RU, target fields, AGC interlock and scope readout passed",readout);
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
