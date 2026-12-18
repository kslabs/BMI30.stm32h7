// Run from the repository root with Node, Playwright and a local Chrome installation.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const {execFileSync}=require('node:child_process');
const vm=require('node:vm');
const data=JSON.parse(execFileSync(process.env.PYTHON || 'python',['-B','-c',String.raw`
import ast, gzip, json, re, sys
from pathlib import Path
sys.stdout.reconfigure(encoding='utf-8')
p=Path("Runtime/RaspberryPi/host/bmi30_split_bundles/2026-12-18-183000-agc/project")
s=(p/"hotspot_info_server.py").read_text(encoding="utf-8")
def literal(text, name):
    return ast.literal_eval(re.search("^"+name+" = (.*)$",text,re.M)[1])
assets=literal(s,"LANGUAGE_FILES")
tag=literal(s,"BMI30_I18N_BOOTSTRAP")
section=re.search(r'<section id="digital-pot".*?</section>',s,re.S)[0]
script=re.search(r"\(function \(\) \{\{\s+const box = document.getElementById\('digital-pot'\).*?\}\}\(\)\);",s,re.S)[0]
html=literal((p/'host/BMI30.001.py.2026-11-06-111748').read_text(encoding='utf-8'),"SERVICE_HTML")
print(json.dumps(dict(section=section,tag=tag,script=script.replace("{{","{").replace("}}","}"),html=html,
    assets={k:gzip.decompress(v).decode() for k,v in assets.items()})))
`],{maxBuffer:20e6}));
(async()=>{
  for(const [,js] of data.html.matchAll(/<script>([\s\S]*?)<\/script>/gi)) new vm.Script(js);
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try {
    const page=await browser.newPage({viewport:{width:375,height:720}});
    page.setDefaultTimeout(4000);
    const errors=[];
    page.on('pageerror',err=>errors.push(err.message));
    const state={channels:[256,179],targets:{},supported:true,available:true,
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
          if('auto_requested' in body)state.auto_active=state.auto_requested=body.auto_requested;
          return route.fulfill({json:{ok:true,digital_pot:state}});
        }
        return route.fulfill({json:state});
      }
      if(name==='scope')return route.fulfill({body:data.html,contentType:'text/html; charset=utf-8'});
      if(name==='status')return route.fulfill({json:{detector:{agc:{upper:{target:1200,input_level:842,gain:1.06927},lower:{target:750,input_level:11250,gain:1/15}}}}});
      if(name!=='')return route.fulfill({json:{}});
      return route.fulfill({contentType:'text/html; charset=utf-8',body:'<!doctype html><html lang="en"><head>'+data.tag+'</head><body><button data-panel="operation"></button><div id="panel-operation" class="is-active">'+data.section+'</div><script>'+data.script+'</script></body></html>'});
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
    await page.evaluate(()=>window.BMI30I18n.setLanguage('ru'));
    await page.waitForFunction(()=>document.querySelector('#digital-pot').innerText.includes('Целевой уровень n'));
    assert.ok((await page.locator('#digital-pot').innerText()).includes('АРУ'));
    await auto.uncheck();
    await page.waitForFunction(()=>!document.querySelector('[data-pot-range]').disabled);
    assert.equal(state.auto_active,false);
    await page.goto('http://agc.test/scope');
    await page.waitForFunction(()=>typeof detectorNoiseHtml==='function');
    await page.waitForFunction(()=>document.querySelector('#detUpperNoise')?.textContent.includes('1200'));
    const readout=await page.locator('#detUpperNoise .det-noise-num').allTextContents();
    assert.deepEqual(readout,['1200','842','×1.069']);
    assert.deepEqual(await page.locator('#detLowerNoise .det-noise-num').allTextContents(),['750','11250','×0.067']);
    for(const width of [375,1280]){
      await page.setViewportSize({width,height:720});
      const box=await page.locator('#detUpperNoise').boundingBox();
      const bounds=await page.locator('#detUpperNoise i').evaluateAll(nodes=>nodes.map(el=>{
        const r=el.getBoundingClientRect();
        return [r.left,r.right,el.scrollWidth-el.clientWidth];
      }));
      assert.ok(bounds.every(([l,r,overflow],i)=>l>=0 && r<=width && overflow<2 && (!i||l>=bounds[i-1][1]-1)),JSON.stringify(bounds));
      assert.ok(box && box.x>=0 && box.x+box.width<=width+1,JSON.stringify(box));
    }
    assert.deepEqual(errors,[]);
    console.log("Portal EN/RU, target fields, AGC interlock and scope readout passed",readout);
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
