import {randomUUID} from 'node:crypto';
import catalog from './knowledge.json' with {type:'json'};
import {check} from './domain.mjs';
const key='knowledge:portraits';
async function load(db){const row=await db.prepare('SELECT payload,version FROM workspace WHERE id=?').bind(key).first();return {portraits:row?JSON.parse(row.payload).portraits:[],revision:row?.version||0};}
export async function readKnowledge(db,user){const data=await load(db),portraits=data.portraits.filter(p=>user.role==='admin'||p.published);return {...catalog,portraitsRevision:user.role==='admin'?data.revision:undefined,articles:[...catalog.articles,{id:'candidate-portraits',title:'Портреты кандидатов',category:'Подбор',origin:'База команды',summary:'Требования по ролям, обязательные критерии и вопросы для интервью.',portraits,blocks:[{type:'portraits'}]}]};}
export async function writePortrait(db,user,input){
 check(user.role==='admin');const data=await load(db);check(input.revision===data.revision,'Портреты изменились. Обновите страницу и повторите сохранение.',409);const value=input.value||{},old=data.portraits.find(p=>p.id===value.id);check(!value.id||old,'Портрет не найден',404);
 const limits={title:160,position:160,grade:80,responsibilities:6000,mustHave:6000,niceToHave:6000,redFlags:6000,questions:6000,sourceUrl:2000},portrait={id:old?.id||randomUUID(),published:value.published===true,createdAt:old?.createdAt||new Date().toISOString(),updatedAt:new Date().toISOString()};
 for(const [field,limit]of Object.entries(limits)){check(value[field]==null||typeof value[field]==='string','Проверьте текст портрета',400);portrait[field]=String(value[field]||'').trim();check(portrait[field].length<=limit,'Текст слишком длинный',400);}
 check(portrait.title&&portrait.position,'Укажите название и позицию',400);check(!portrait.published||portrait.mustHave,'Для публикации заполните обязательные критерии',400);
 if(portrait.sourceUrl){let url;try{url=new URL(portrait.sourceUrl);}catch{}check(url?.protocol==='https:'&&!url.username&&!url.password,'Источник должен быть ссылкой HTTPS',400);}
 if(old)data.portraits[data.portraits.indexOf(old)]=portrait;else{check(data.portraits.length<200,'Слишком много портретов',400);data.portraits.push(portrait);}
 const payload=JSON.stringify({portraits:data.portraits}),now=Date.now();const result=data.revision?await db.prepare('UPDATE workspace SET payload=?,version=version+1,updated_at=? WHERE id=? AND version=?').bind(payload,now,key,data.revision).run():await db.prepare('INSERT OR IGNORE INTO workspace (id,payload,version,updated_at) VALUES (?,?,1,?)').bind(key,payload,now).run();check(result.meta.changes===1,'Портреты изменились. Обновите страницу.',409);
 await db.prepare('INSERT INTO audit_log (id,account_id,action,resource,created_at) VALUES (?,?,?,?,?)').bind(randomUUID(),user.id,'portrait_saved',portrait.id,now).run();return readKnowledge(db,user);
}
