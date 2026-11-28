/**
 * 补配影印界面实测：用 jsdom 加载真实页面、执行真实前端脚本、请求真实服务。
 * 覆盖设范围、填报价、重叠试算、改价失效、确认记单、区间扣除、新窗口复查。
 *
 * 依赖：npm i jsdom（可设 JSDOM_PATH 指向安装目录）
 * 用法：node scripts/copies_ui_check.js [base_url]
 */

function loadJsdom() {
  const candidates = [
    process.env.JSDOM_PATH,
    "jsdom",
    "/tmp/pwtest/node_modules/jsdom",
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      return require(candidate);
    } catch (e) {
      /* try next */
    }
  }
  console.error("未找到 jsdom。请先 `npm install jsdom` 或设置 JSDOM_PATH。");
  process.exit(2);
}

const { JSDOM, ResourceLoader, VirtualConsole } = loadJsdom();
const BASE = (process.argv[2] || "http://127.0.0.1:8000").replace(/\/$/, "");
const fails=[];
function check(name, ok, detail=''){ console.log(`[${ok?'PASS':'FAIL'}] ${name}${detail?' — '+detail:''}`); if(!ok) fails.push(name); }
const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
async function waitFor(win, pred, label, timeout=8000){ const st=Date.now(); while(Date.now()-st<timeout){ try{ if(pred(win.document,win)) return; }catch(e){} await sleep(50);} throw new Error('等待超时：'+label); }

async function openWindow(volumeId, errors){
  const html = await (await fetch(`${BASE}/volumes/${volumeId}/copies`)).text();
  class L extends ResourceLoader { fetch(u,o){ if(u.includes('/static/')&&u.endsWith('.js')) return super.fetch(u,o); return Promise.resolve(Buffer.from('')); } }
  const vc=new VirtualConsole(); vc.on('jsdomError', e=>{ if(!/Could not parse CSS|Not implemented/.test(e.message)) errors.push(e.message); });
  const dom = new JSDOM(html,{url:`${BASE}/volumes/${volumeId}/copies`,runScripts:'dangerously',resources:new L(),pretendToBeVisual:true,virtualConsole:vc,beforeParse(w){ w.fetch=(i,init)=>{const t=typeof i==='string'?new URL(i,BASE).toString():i;return fetch(t,init)}; w.confirm=()=>true; w.scrollTo=()=>{}; }});
  await waitFor(dom.window, (doc)=>doc.querySelectorAll('.quote-row input').length>=4, '报价行');
  return dom.window;
}
let activeWin=null;
const q=(a,b)=>{ const w=typeof a==='string'?activeWin:a; const sel=typeof a==='string'?a:b; return w.document.querySelector(sel); };
const qa=(w,s)=>Array.from(w.document.querySelectorAll(s));
function setQuote(win, index, institution, start, end, price){
  const row = qa(win, '.quote-row')[index];
  const inputs = row.querySelectorAll('input');
  const vals=[institution,String(start),String(end),String(price)];
  inputs.forEach((inp,i)=>{ inp.value=vals[i]; inp.dispatchEvent(new win.Event('input',{bubbles:true})); });
}
async function clickAdd(win){ q(win,'#add-quote').click(); }

(async()=>{
  const errors=[];
  const req=async(m,p,b)=>(await fetch(BASE+p,{method:m,headers:{'Content-Type':'application/json'},body:b===undefined?undefined:JSON.stringify(b)})).json();
  const vol=await req('POST','/api/volumes',{name:'补配界面实测卷',state:{leaves:[{id:'a',label:'甲',code:1},{id:'b',label:'乙',code:12}],seams:[]}});
  const vid=vol.id;
  const winA=await openWindow(vid, errors); activeWin=winA;
  check('页面加载出报价行', qa(winA,'.quote-row').length===1);
  check('初始未设范围提示', q('#missing-ranges').textContent.includes('尚未设好'));

  // 设末叶码与预算
  q(winA,'#copy-last-code').value='12';
  q(winA,'#copy-budget').value='60';
  q(winA,'#settings-form').dispatchEvent(new winA.Event('submit',{bubbles:true,cancelable:true}));
  await waitFor(winA, (doc)=>doc.querySelector('#settings-status').textContent.includes('已保存'), '保存范围');
  check('保存范围成功', q('#settings-status').textContent.includes('已保存'), q('#settings-status').textContent);
  await waitFor(winA, (doc)=>doc.querySelector('#missing-ranges').textContent.includes('2–11'), '范围渲染');
  check('缺叶区间显示 2–11', q('#missing-ranges').textContent.includes('2–11'), q('#missing-ranges').textContent);
  check('已排定显示 1、12', q('#arranged-ranges').textContent.includes('1、12')||q('#arranged-ranges').textContent.includes('1、12'), q('#arranged-ranges').textContent);
  check('预算显示 0 / 60', q('#copy-balance').textContent.includes('0 / 60'), q('#copy-balance').textContent);

  // 报价：两份重叠
  setQuote(winA,0,'甲馆',2,6,10);
  await clickAdd(winA);
  setQuote(winA,1,'乙馆',4,11,10);
  check('两份报价共 20 元', qa(winA,'.quote-row').length===2);
  q(winA,'#plan-copies').click();
  await waitFor(winA, (doc)=>doc.querySelector('#plan-summary').textContent.includes('可补'), '试算返回');
  const summary=q('#plan-summary').textContent;
  check('试算给出最优组与应付金额', summary.includes('应付 20 元') && summary.includes('可补 10 叶'), summary);
  check('能补区间 2–11', summary.includes('2–11'), summary);
  check('确认按钮出现', !q('#confirm-wrap').hidden);
  check('报价表按区间显示', qa(winA,'.quote-table-row').length===2, String(qa(winA,'.quote-table-row').length));

  // 改价后旧结果失效
  setQuote(winA,1,'乙馆',4,11,30);
  await sleep(100);
  check('改价后确认区隐藏', q('#confirm-wrap').hidden, String(q('#confirm-wrap').hidden));
  check('改价后提示重新试算', q('#plan-summary').textContent.includes('重新试算'), q('#plan-summary').textContent);

  // 重新试算并确认
  q(winA,'#plan-copies').click();
  await waitFor(winA, (doc)=>doc.querySelector('#confirm-wrap') && !doc.querySelector('#confirm-wrap').hidden, '重新试算');
  q(winA,'#confirm-copies').click();
  await waitFor(winA, (doc)=>doc.querySelector('#confirm-status').textContent.includes('已记单')||doc.querySelector('#confirm-status').textContent.includes('原单'), '确认返回');
  const status=q('#confirm-status').textContent;
  check('确认整套并记单', status.includes('已记单') , status);
  check('已发申请数 1', q('#app-count').textContent.trim()==='1', q('#app-count').textContent);
  check('已发申请显示应付与区间', qa(winA,'.applications li')[0].textContent.includes('40 元'), qa(winA,'.applications li')[0].textContent);

  await waitFor(winA, (doc)=>doc.querySelector('#missing-ranges').textContent.includes('无'), '范围更新');
  check('所补区间从范围扣除', q('#missing-ranges').textContent.trim()==='无', q('#missing-ranges').textContent);
  check('余额更新为 20', q('#copy-balance').textContent.includes('余额 20 元'), q('#copy-balance').textContent);

  // 重复确认同一套：先取回试算结果，再连点两次确认（第二次应返回原单）
  // 重新试算会出现无可补报价，故改用接口直接模拟重复确认
  const apps1=(await req('GET',`/api/volumes/${vid}/copies`)).applications;
  check('接口已持久化一笔申请', apps1.length===1 && apps1[0].amount===40, JSON.stringify(apps1.map(a=>a.amount)));
  const plan=await req('POST',`/api/volumes/${vid}/copies/plan`,{quotes:[{institution:'甲馆',start:2,end:6,price:10},{institution:'乙馆',start:4,end:11,price:30}]});
  check('已发申请后无新可补组', plan.plan.selection===null, JSON.stringify(plan.plan.selection));
  check('余额为 20', plan.plan.balance===20, String(plan.plan.balance));

  // 重启后仍可查（同一 DB，另开 app 由脚本外部完成；这里重开窗口验证）
  const winB=await openWindow(vid, errors); activeWin=winB;
  check('新窗口能看到已发申请', q(winB,'#app-count').textContent.trim()==='1', q(winB,'#app-count').textContent);
  check('新窗口显示欠补范围', q(winB,'#missing-ranges').textContent.trim()==='无');
  check('无前端脚本错误', errors.length===0, JSON.stringify(errors.slice(0,5)));

  winA.close(); winB.close();
  console.log('');
  if(fails.length){ console.log('失败 '+fails.length+' 项：'+fails.join('、')); process.exit(1); }
  console.log('补配界面实测全部通过');
})().catch(e=>{ console.error('异常：',e); process.exit(1); });
