import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import seed from '../seed/state.json' with {type:'json'};
class FixedDate extends Date {constructor(...args){super(...(args.length?args:['2026-11-04T12:00:00']));}}
const el={addEventListener(){},classList:{add(){},remove(){}}};
const context=vm.createContext({console,structuredClone,Date:FixedDate,crypto:globalThis.crypto,URLSearchParams,setInterval(){},setTimeout(){},clearTimeout(){},document:{addEventListener(){},getElementById(){return el}},window:{addEventListener(){}},location:{hash:''},seed});
for(const file of ['quality.js','stages.js','performance.js','recruiters.js','app.js'])vm.runInContext(fs.readFileSync(new URL('../public/'+file,import.meta.url),'utf8').replace(/initializeAuth\(\);\s*$/,''),context);
const run=s=>vm.runInContext(s,context);
let checks=0;function eq(s,want){assert.deepEqual(run(s),want,s);checks++;}
run(`db=structuredClone(seed);currentUser={role:'admin'};month='2026-11';owner='Other';
db.settings.holidays=[];db.settings.norms=[100,20,10,5,1,1];db.settings.weights=[.15,.1,.15,.2,.25,.15];db.settings.priorities={Critical:3,High:2,Medium:1,Low:.5};db.settings.team=[{name:'Test',role:'Рекрутер',start:'2026-11-02',end:'',bonus:true},{name:'Lead',role:'Руководитель',start:'2026-11-02',end:'',bonus:false}];
db.jobs=[{id:'A',title:'Critical active',owner:'Test',priority:'Critical',opened:'2026-11-02',planned:'2026-11-03',stage:'В работе',places:2,sla:1},{id:'B',title:'High active',owner:'Test',priority:'High',opened:'2026-11-02',planned:'2026-11-30',stage:'В работе',places:1,sla:20},{id:'C',title:'Paused',owner:'Test',priority:'Critical',opened:'2026-11-02',planned:'2026-11-03',stage:'На стопе',places:1,sla:1},{id:'D',title:'Closed',owner:'Test',priority:'High',opened:'2026-11-02',planned:'2026-11-02',stage:'В работе',places:1,sla:1}];
db.offers=[{id:'O1',owner:'Test',jobId:'A',joined:'Да',status:'Принят',sent:'2026-11-02',response:'2026-11-02',start:'2026-11-03'}, {id:'O2',owner:'Test',jobId:'D',joined:'Да',status:'Принят',sent:'2026-11-02',start:'2026-11-03'}];
db.diary=[{id:'d1',owner:'Test',date:'2026-11-02',jobId:'A',values:[100,0,0,0,0]},{id:'d2',owner:'Test',date:'2026-11-02',jobId:'B',values:[50,0,0,0,0]},{id:'d3',owner:'Test',date:'2026-11-03',jobId:'A',values:[null,null,null,5,null]},{id:'future',owner:'Test',date:'2026-11-05',jobId:'A',values:[999,999,999,999,999]},{id:'other',owner:'Other',date:'2026-11-02',jobId:'A',values:[999,999,999,999,999]}];`);
eq('controlData("Test").period.elapsed',3);
eq('controlData("Test").period.total',21);
eq('controlData("Test").plans[0]',300);
eq('controlData("Test").targets[0]',2100);
eq('controlData("Test").facts[0]',150);
eq('controlData("Test").facts[3]',5);
eq('controlData("Test").facts[5]',2);
eq('controlData("Test").observed[0]',1); // Two vacancies do not double the count of reporting days.
eq('controlData("Test").observed[3]',2);
eq('controlData("Test").active.length',2);
eq('controlData("Test").late.length',1); // Paused and closed are excluded from current overdue.
eq('controlData("Test").known.length',1);
eq('controlData("Test").onTime.length',0);
eq('criticalData("Test").target',.6); // Uses current workload, not number of diary rows.
eq('Math.round(criticalData("Test").actual*100)',82);
eq('criticalData("Test").jobs.length',1);
eq('criticalData("Test").jobs[0].last','2026-11-03');
eq('criticalData("Test").jobs[0].idle',1);
eq('criticalData("Test").jobs[0].offers.length',1);
eq('criticalData("Test").jobs[0].hires.length',1);
eq('controlPanel(["Test"]).includes("Все этапы Хантфлоу")',true);
eq('controlPanel(["Test"]).includes("Просрочено")',true);
eq('controlPanel(["Lead"]).includes("KPI рассчитывается только")',true);
eq('criticalPanel(["Test"]).includes("не измеряют трудозатраты")',true);
eq('owner','Other');
run('db.diary=[];');
eq('criticalData("Test").actual',null);
eq('controlData("Test").plans[0]',300); // Missing diary never shrinks a KPI plan.
eq('controlData("Test").observed[0]',0);
run('db.diary=[{id:"zero",owner:"Test",date:"2026-11-04",jobId:"A",values:[0,0,0,0,0]}];');
eq('controlData("Test").observed[0]',1);
eq('criticalData("Test").jobs[0].last','2026-11-03'); // Explicit zero is coverage, not a positive effort event.
run('db.settings.team[0].end="2026-11-03";');
eq('controlData("Test").period.elapsed',2);
eq('controlData("Test").period.total',2);
eq('controlData("Test").observed[0]',0);
run('month="2026-12";');
eq('controlData("Test").period.elapsed',0);
eq('controlData("Test").period.total',0);
run('month="2026-11";db.settings.holidays=["2026-11-03"];');
eq('controlData("Test").period.elapsed',1);
run('location.hash=recruiterHref("Test","critical");readRoute();');
eq('recruiterTab','critical');
run('currentUser={role:"recruiter",recruiter:"Test"};readRoute();');
eq('page','recruiters');eq('recruiterName','Test');
console.log(checks+' KPI calendar, coverage, SLA, critical attribution and route checks passed.');
