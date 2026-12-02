import assert from 'node:assert/strict';
import test from 'node:test';
import {createRequire,Module} from 'node:module';
import {fileURLToPath} from 'node:url';
const require=createRequire(new URL('../package.json',import.meta.url));
const React=require('react'),{renderToStaticMarkup}=require('react-dom/server'),{StaticRouter}=require('react-router-dom');
const entry=fileURLToPath(new URL('../src/questionAnalysis.tsx',import.meta.url)), mod=new Module(entry);mod.paths=require.resolve.paths('react');
mod._compile(require('esbuild').buildSync({entryPoints:[entry],bundle:true,write:false,platform:'node',format:'cjs',packages:'external',loader:{'.css':'empty'}}).outputFiles[0].text,entry);
const base={project:{id:'synthetic'},jobs:[],capabilities:{insight_projections:false}};
for (const state of ['absent','undetermined']) test(`saved summary remains visible with ${state} judgment`,()=>{
 const html=render({...base,page_summaries:{competition:{text:'独立摘要已有可读内容',date:'2026-11-11',refs:[]}}},{record:{analysis:{position:{summary:'',state}}},generation_available:true});
 assert.match(html,/独立摘要已有可读内容/);assert.doesNotMatch(html,/材料尚未到达|没有通过核验的依据/);
});
function render(detail,view,question='position',companyProgress) {return renderToStaticMarkup(React.createElement(StaticRouter,{location:'/?question='+question},React.createElement(mod.exports.QuestionAnalysis,{detail,view,error:null,goto(){},companyProgress})));}
const companyEvent = {project_id:'synthetic', category:'company', status:'new', importance:'major', importance_status:'assessed', title:'合成公司获 300 万元订单', published_at:'2026-11-27T12:00:00Z', url:'https://example.test/order'};
const progress = (events, state='ready', complete=true, summary) => mod.exports.selectCompanyProgress(events,'synthetic',state,complete,summary);
test('an independent summary is accessible before a cross-analysis verdict exists',()=>{
 const html=render({...base,page_summaries:{competition:{text:'合成同行已完成产品验证。',date:'2026-11-09',refs:[]}}},{record:null,generation_available:true});
 assert.match(html,/合成同行已完成产品验证/);assert.match(html,/综合判断尚未形成/);assert.doesNotMatch(html,/disabled=""/);
 assert.match(html,/role="tabpanel"[^>]*aria-label="竞争位置"/);
});
test('all missing sections remain selectable and preserve the requested empty section',()=>{
 const html=render(base,{record:null,generation_available:true,section_states:{chain:'pending'}},'chain');
 assert.equal((html.match(/role="tab"/g)||[]).length,5);assert.doesNotMatch(html,/disabled=""/);assert.match(html,/role="tabpanel"[^>]*aria-label="产业链"/);assert.match(html,/本轮分析进行中/);
});
test('historical verdict keeps its own summary rather than a newer independent narrative',()=>{
 const html=render({...base,page_summaries:{competition:{text:'独立摘要与旧评级不同',date:'2026-11-09',refs:[]}}},{record:{analysis:{position:{verdict:'behind',summary:'旧判断与其证据一致',for:[],against:[],change_if:[]}}},labels:{position:{behind:'落后'}},generation_available:true});
 assert.match(html,/旧判断与其证据一致/);assert.doesNotMatch(html,/独立摘要与旧评级不同/);
});
test('read-only capability still exposes a saved independent summary without analysis',()=>{
 const html=render({...base,page_summaries:{competition:{text:'已保存且有依据的摘要',date:'2026-11-09',refs:[]}}},{record:null,generation_available:false});
 assert.match(html,/已保存且有依据的摘要/);assert.doesNotMatch(html,/开始 AI 交叉分析/);
});


test('company progress uses public reading without financial judgment or empty chart',()=>{
 const summary={text:'合成公司的方案进入客户交付验证，下一步看验收和跨客户复用。融资用于产线建设。',date:'2026-11-28',refs:[{kind:'public',url:companyEvent.url}],details:[{text:'详细订单口径',refs:[]}]};
 const detail={...base,page_summaries:{external:summary}};
 const view={record:{analysis:{operations:{verdict:'unclear',summary:'缺少现金数据，无法判断',for:[],against:[],change_if:[]}}},labels:{operations:{unclear:'无法判断'}},generation_available:true};
 const html=render(detail,view,'operations',progress([companyEvent],'ready',true,summary));
 assert.match(html,/公司进展<\/span><span class="rj-verdict context" title="公司动态">有重要变化<\/span>/);
 assert.match(html,/rj-tile-summary">合成公司的方案进入客户交付验证，下一步看验收和跨客户复用。<\/span>/);
 assert.match(html,/动态日期 · <time dateTime="2026-11-27">2026-11-27<\/time>/i);
 assert.match(html,/role="tabpanel" aria-label="公司进展"/);
 assert.match(html,/融资用于产线建设/);assert.match(html,/查看依据/);assert.match(html,/查看公司动态/);
 assert.doesNotMatch(html,/缺少现金数据|无法判断|经营与资金|qa-verdict|qa-groups|详细订单口径/);
 assert.equal((html.match(/role="tab"/g)||[]).length,5);
});

test('company progress remains available with no cross-analysis or financial statements',()=>{
 const html=render(base,{record:null,generation_available:true},'operations');
 assert.match(html,/aria-label="公司进展"/);assert.match(html,/生成摘要/);
 assert.match(html,/公司进展<\/span><span class="rj-verdict context" title="公司动态">尚待确认<\/span>/);
 assert.doesNotMatch(html,/摘要日期|动态日期/);
 assert.doesNotMatch(html,/上传财务|经营与资金|资金撑得住|qa-verdict/);
});

test('a public company change does not substitute its headline for an evidence-based reading',()=>{
 const html=render(base,{record:null,generation_available:false},'operations',progress([{...companyEvent,importance:'notable'}]));
 assert.match(html,/公司进展<\/span><span class="rj-verdict context" title="公司动态">有新动态<\/span>/);
 assert.match(html,/影响与下一步待梳理/);
 assert.doesNotMatch(html,/300 万元/);
 assert.match(html,/动态日期 · <time dateTime="2026-11-27">2026-11-27<\/time>/i);
});
test('company progress prefers the major event and excludes pending, undated, dismissed and unrelated records',()=>{
 const updates = [
  {...companyEvent,title:'更晚同行重大动态',category:'competitor'},
  {...companyEvent,title:'别的项目重大动态',project_id:'other'},
  {...companyEvent,title:'待评级的重大动态',importance_status:'pending'},
  {...companyEvent,title:'日期不明的重大动态',published_at:null},
  {...companyEvent,title:'已忽略的重大动态',status:'dismissed'},
  {...companyEvent,title:'更晚的普通关注',published_at:'2026-11-28',importance:'notable'},
  companyEvent,
 ];
 assert.equal(progress(updates).label,'有重要变化');
 assert.equal(progress(updates).date,'2026-11-27');
});
test('only an up-to-date reading linked to the selected company event supplies the opening',()=>{
 const summary = {text:'另一事件的判断。',date:'2026-11-28',refs:[{kind:'public',url:'https://example.test/other'}]};
 assert.match(progress([companyEvent],'ready',true,summary).text,/待梳理/);
 const expired={...summary,refs:[{kind:'public',url:companyEvent.url}],historical:true};
 assert.match(progress([companyEvent],'ready',true,expired).text,/待梳理/);
 assert.match(progress([companyEvent],'ready',true,{...expired,historical:false,date:'2026-11-26'}).text,/待梳理/);
});
test('company progress distinguishes an empty evidence window from a failed or incomplete read',()=>{
 assert.equal(progress([]).label,'未见重要变化');
 assert.equal(progress([{...companyEvent,importance_status:'pending'}]).label,'尚待确认');
 assert.equal(progress([], 'ready', false).label,'尚待确认');
 assert.equal(progress([], 'loading').label,'读取中');
 assert.equal(progress([], 'unavailable').label,'暂未读取');
});
test('the period changes are read under the company progress narrative, not repeated elsewhere',()=>{
 const changes=React.createElement('ol',{className:'top3'},React.createElement('li',null,'合成订单落地'));
 const html=renderToStaticMarkup(React.createElement(StaticRouter,{location:'/?question=operations'},
  React.createElement(mod.exports.QuestionAnalysis,{detail:base,view:{record:null,generation_available:true},error:null,goto(){},changes})));
 const panel=html.slice(html.indexOf('aria-label="公司进展" class="qa-panel'));
 assert.match(panel,/近 60 天重要变化[\s\S]*合成订单落地[\s\S]*查看公司动态/);
 assert.match(panel,/<details class="qa-company-changes"><summary[^>]*>近 60 天重要变化与依据<\/summary>/);
 const other=renderToStaticMarkup(React.createElement(StaticRouter,{location:'/?question=chain'},
  React.createElement(mod.exports.QuestionAnalysis,{detail:base,view:{record:null,generation_available:true},error:null,goto(){},changes})));
 assert.doesNotMatch(other,/合成订单落地/);
});

test('cited progress and an identified route can be read without assigning a formal rating',()=>{
 const signal={text:'合成方案已进入客户验证',refs:[{kind:'public',code:'S1',url:'https://example.test/project',date:'2024-11-18'}]};
 const view={record:{analysis:{position:{verdict:'unclear',summary:'已有客户进展可跟踪',for:[signal],change_if:['出现可比项目时更新']},technology:{maturity:'unclear',summary:'已明确技术方向',route:'芯粒互联',consensus:'forming',academic:[],industry:[signal],risks:[]}}},labels:{position:{unclear:'未定'},maturity:{unclear:'未定'},consensus:{forming:'共识正在形成'}},generation_available:true,section_states:{position:'published',technology:'published'}};
 const position=render(base,view,'position');
 const technology=render(base,view,'technology');
 assert.match(position,/class="qa-verdict context" title="阶段观察">阶段进展<\/strong>/);
 assert.match(technology,/class="qa-verdict context" title="阶段观察">路线已明确<\/strong>/);
 assert.match(position,/竞争进展时间线[\s\S]*2024-11-18[\s\S]*进展依据[\s\S]*合成方案已进入客户验证/);
 assert.match(technology,/技术路线与进展[\s\S]*芯粒互联[\s\S]*技术与验证线索[\s\S]*合成方案已进入客户验证/);
 assert.match(technology,/行业共识刻度/);
 assert.doesNotMatch(position,/已保存的判断/);
 assert.doesNotMatch(technology,/技术路线定位|成熟度 · 未定/);
 assert.match(position,/本轮形成 0\/4 项判断/);
 assert.doesNotMatch(position+technology,/待补证据|查看监控范围|出现可比项目时更新/);
 const old={...view,record:{...view.record,section_versions:{position:{status:'stale'}}}};
 assert.match(render(base,old,'position'),/qa-verdict [^>]*>未定<\/strong>/);
 const uncited={...view,record:{analysis:{position:{verdict:'unclear',summary:'无法核验的进展',for:[{...signal,refs:[]}]}}}};
 assert.match(render(base,uncited,'position'),/qa-verdict [^>]*>未定<\/strong>/);
});
test('the page opens on company progress even when another question has the only verdict',()=>{
 const view={record:{analysis:{position:{verdict:'behind',summary:'仅竞争位置已发布',for:[],against:[],change_if:[]}}},labels:{position:{behind:'落后'}},generation_available:true};
 const html=renderToStaticMarkup(React.createElement(StaticRouter,{location:'/'},
  React.createElement(mod.exports.QuestionAnalysis,{detail:base,view,error:null,goto(){},changes:React.createElement('p',null,'合成关键事件')})));
 assert.match(html,/role="tabpanel" aria-label="公司进展"[\s\S]*合成关键事件/);
});
test('without an analysis extension the period changes are still shown',()=>{
 const html=renderToStaticMarkup(React.createElement(StaticRouter,{location:'/'},
  React.createElement(mod.exports.QuestionAnalysis,{detail:base,view:{record:null,generation_available:false},error:null,goto(){},changes:React.createElement('p',null,'合成关键事件')})));
 assert.match(html,/暂无判断记录[\s\S]*近 60 天重要变化[\s\S]*合成关键事件/);
});

test('four published records distinguish three conclusions and a direction still undetermined', () => {
 const view={record:{analysis:{
  position:{verdict:'leading',summary:'竞争位置分析'},
  technology:{maturity:'advanced',summary:'技术路线分析',academic:[],industry:[],risks:[]},
  chain:{verdict:'steady',summary:'产业链分析'},
  industry:{verdict:'unclear',summary:'',state:'judged'},
 }},labels:{position:{leading:'领先'},maturity:{advanced:'较先进'},chain:{steady:'平稳'},industry:{unclear:'未定'}},
  generation_available:true,section_states:{position:'published',technology:'published',chain:'published',industry:'published',operations:'retired'}};
 const html=render(base,view,'industry');
 assert.match(html,/本轮形成 3\/4 项判断 · 1 项已整理、未定/);
 assert.match(html,/行业环境[\s\S]*?rj-verdict [^>]*>未定/);
 assert.doesNotMatch(html,/4\/4 项判断/);
});

test('an Agent result does not count as a conclusion of the prior API round', () => {
 const view={record:{origin:{kind:'agent',producer:'Codex'},analysis:{position:{verdict:'leading',summary:'Agent 记录'}}},
  labels:{position:{leading:'领先'}},generation_available:true,section_states:{position:'published',technology:'pending'}};
 const html=render(base,view);
 assert.match(html,/Agent 记录/);
 assert.doesNotMatch(html,/本轮形成|显示上次判断/);
});

test('a focused position result shows milestones as evidence and leaves other conclusions outside its round', () => {
 const view = {
  record: {analysis: {position: {
   verdict: 'unclear', confidence: 'low', summary: '已完成联合演示，关注客户选型。',
   reason_codes: ['peer_evidence_scope'], state: 'judged',
   for: [{text: '单通道400G参数', refs: []}], against: [],
  }}},
  labels: {position: {unclear: '无法判断'}}, generation_available: true, section_states: {position: 'published'},
 };
 const html = render(base, view);
 assert.match(html, /阶段进展[\s\S]*查看全部依据/);
 assert.match(html, /进展 1 · 同口径对照 0/);
 assert.doesNotMatch(html, /本轮形成|无法判断|把握低|单通道400G参数|qa-visual/);
});
