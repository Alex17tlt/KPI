import { randomBytes, createHash, createHmac, timingSafeEqual, scrypt } from 'node:crypto';
import { huntflowRoute } from './huntflow.mjs';
import { configureSync, prepareSync, prepareHistory, stepSync, previewSync, applySync, syncStatus } from './huntflow-sync.mjs';
import initialState from '../seed/state.json' with {type:'json'};
import {readKnowledge,writePortrait} from './knowledge.mjs';
import {hrppRoute} from './hrpp.mjs';
import {withCurrentBonusRates} from './bonus-rates.mjs';
import { ADMIN_EMAIL, AppError, check, safeUser, scopeState, applyOperations } from './domain.mjs';

const SESSION_SECONDS=7*24*60*60, HOUR=3600000;
const hash=x=>createHash('sha256').update(x).digest('hex');
const random=()=>randomBytes(32).toString('hex');
const emailValue=x=>String(x||'').trim().toLowerCase();
const validEmail=x=>typeof x==='string'&&x.length<=254&&/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(x);
const validPassword=x=>typeof x==='string'&&x.length>=12&&x.length<=128&&!['password1234','123456789012','qwerty123456'].includes(x.toLowerCase());
const derive=(password,salt)=>new Promise((resolve,reject)=>scrypt(password,salt,32,{N:32768,r:8,p:3,maxmem:64*1024*1024},(err,key)=>err?reject(err):resolve(key)));
async function passwordHash(password,pepper,salt=randomBytes(16).toString('hex')){check(pepper&&pepper.length>=32,'Авторизация ещё не настроена',503);const input=createHmac('sha256',pepper).update(password).digest('hex'),key=await derive(input,salt);return `scrypt$32768$8$3$${salt}$${key.toString('hex')}`;}
async function verifyPassword(password,stored,pepper){if(typeof password!=='string'||password.length>128)return false;const parts=String(stored||'').split('$'),salt=parts.length===6?parts[4]:'c23bab9841d76a344d688e752d6eb0f8',actual=await passwordHash(password,pepper,salt),a=Buffer.from(actual),b=Buffer.from(stored||'');return a.length===b.length&&timingSafeEqual(a,b);}
const publicAccount=u=>safeUser(u);
const cookieName=request=>new URL(request.url).protocol==='https:'?'__Host-seven_session':'seven_local_session';
const cookie=(req,token,seconds=SESSION_SECONDS)=>`${cookieName(req)}=${token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=${seconds}${new URL(req.url).protocol==='https:'?'; Secure':''}`;
const tokenFrom=req=>(req.headers.get('cookie')||'').split(';').map(x=>x.trim()).find(x=>x.startsWith(cookieName(req)+'='))?.split('=')[1]||'';
const headers={'Cache-Control':'no-store','Content-Type':'application/json; charset=utf-8','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer'};
function json(data,status=200,extra={}){return new Response(JSON.stringify(data),{status,headers:{...headers,...extra}});}
function originCheck(request){const url=new URL(request.url);check(request.headers.get('origin')===url.origin,'Запрос с другого сайта запрещён');check(request.headers.get('sec-fetch-site')!=='cross-site','Запрос с другого сайта запрещён');check((request.headers.get('content-type')||'').startsWith('application/json'),'Ожидается JSON',415);}
async function body(request){const declared=Number(request.headers.get('content-length')||0);check(declared<=2000000,'Запрос слишком большой',413);const text=await request.text();check(text.length<=2000000,'Запрос слишком большой',413);try{return JSON.parse(text)}catch{throw new AppError(400,'Некорректный JSON')}}
async function rate(db,key,max,ttl){const now=Date.now(),k=hash(key);const row=await db.prepare('INSERT INTO rate_limits (key,count,expires) VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET count=CASE WHEN expires<? THEN 1 ELSE count+1 END, expires=CASE WHEN expires<? THEN excluded.expires ELSE expires END RETURNING count').bind(k,now+ttl,now,now).first();check(row.count<=max,'Слишком много попыток. Попробуйте позже.',429);}
async function audit(db,id,action,resource){await db.prepare('INSERT INTO audit_log (id,account_id,action,resource,created_at) VALUES (?,?,?,?,?)').bind(random(),id,action,resource,Date.now()).run();}
async function session(request,db){const token=tokenFrom(request);if(!/^[a-f0-9]{64}$/.test(token))return null;return db.prepare('SELECT accounts.*, sessions.csrf, sessions.token_hash FROM sessions JOIN accounts ON accounts.id=sessions.account_id WHERE sessions.token_hash=? AND sessions.expires>?').bind(hash(token),Date.now()).first();}
async function requireUser(request,db,active=true){const user=await session(request,db);check(user,'Войдите в аккаунт',401);check(user.status!=='disabled','Доступ к аккаунту отключён',403);if(active)check(user.status==='active','Администратор ещё не подтвердил доступ',403);if(request.method!=='GET')check(request.headers.get('x-csrf-token')===user.csrf,'Обновите страницу и повторите запрос',403);return user;}
async function issueSession(request,db,user){const token=random(),csrf=random(),now=Date.now();await db.batch([db.prepare('DELETE FROM sessions WHERE expires<?').bind(now),db.prepare('INSERT INTO sessions (token_hash,account_id,csrf,expires,created_at) VALUES (?,?,?,?,?)').bind(hash(token),user.id,csrf,now+SESSION_SECONDS*1000,now)]);return json({user:publicAccount(user),csrf},200,{'Set-Cookie':cookie(request,token)});}
async function loadState(db) {
 for (let attempt=0; attempt<4; attempt++) {
  const row=await db.prepare('SELECT payload, version FROM workspace WHERE id=?').bind('main').first();
  if (!row) {
   await db.prepare('INSERT OR IGNORE INTO workspace (id,payload,version,updated_at) VALUES (?,?,1,?)')
    .bind('main',JSON.stringify(withCurrentBonusRates(initialState)),Date.now()).run();
   continue;
  }
  const original=JSON.parse(row.payload);
  const data=withCurrentBonusRates(original);
  if (data===original) return {data,version:row.version};
  const result=await db.prepare('UPDATE workspace SET payload=?,version=version+1,updated_at=? WHERE id=? AND version=?')
   .bind(JSON.stringify(data),Date.now(),'main',row.version).run();
  if (result.meta.changes===1) return {data,version:row.version+1};
 }
 throw new AppError(409,'Данные изменились. Обновите страницу и повторите действие.');
}
export async function handleApi(request,env){
 try{
  check(env.DB,'База данных ещё не подключена',503);
  const db=env.DB,url=new URL(request.url),path=url.pathname;
  if(!['GET','POST'].includes(request.method))return json({error:'Метод не поддерживается'},405);
  if(request.method==='POST')originCheck(request);
  const input=request.method==='POST'?await body(request):null;
  const ip=request.headers.get('cf-connecting-ip')||'local';
  if(path==='/api/auth/me'&&request.method==='GET'){
   const user=await session(request,db);return json({user:user?publicAccount(user):null,csrf:user?.csrf||null});
  }
  if(path==='/api/auth/setup-info'&&request.method==='POST'){
   check(typeof input.token==='string'&&input.token.length===64&&env.ADMIN_SETUP_TOKEN_HASH===hash(input.token)&&Number(env.ADMIN_SETUP_EXPIRES)>Date.now(),'Ссылка активации недействительна или устарела',403);
   check(!await db.prepare('SELECT id FROM accounts WHERE id=?').bind('administrator').first(),'Аккаунт администратора уже активирован',409);
   return json({email:ADMIN_EMAIL});
  }
  if(path==='/api/auth/setup'&&request.method==='POST'){
   await rate(db,'setup:'+ip,6,HOUR);
   check(typeof input.token==='string'&&input.token.length===64&&env.ADMIN_SETUP_TOKEN_HASH===hash(input.token)&&Number(env.ADMIN_SETUP_EXPIRES)>Date.now(),'Ссылка активации недействительна или устарела',403);
   check(validPassword(input.password),'Пароль должен содержать от 12 до 128 символов',400);
   const now=Date.now(),password=await passwordHash(input.password,env.AUTH_PEPPER);
   const result=await db.prepare('INSERT OR IGNORE INTO accounts (id,email,name,role,status,recruiter,password_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)').bind('administrator',ADMIN_EMAIL,'Анна','admin','active',null,password,now,now).run();
   check(result.meta.changes===1,'Аккаунт администратора уже активирован',409);
   const user=await db.prepare('SELECT * FROM accounts WHERE id=?').bind('administrator').first();await loadState(db);await audit(db,user.id,'admin_activated','account');return issueSession(request,db,user);
  }
  if(path==='/api/auth/register'&&request.method==='POST'){
   const email=emailValue(input.email),name=String(input.name||'').trim();
   check(validEmail(email)&&name.length>=2&&name.length<=80,'Проверьте имя и почту',400);check(validPassword(input.password),'Придумайте пароль от 12 до 128 символов',400);check(email!==ADMIN_EMAIL,'Эта почта предназначена для администратора',400);
   await rate(db,'register:'+ip,5,HOUR);await rate(db,'register-email:'+email,3,HOUR);
   const now=Date.now(),id=random(),password=await passwordHash(input.password,env.AUTH_PEPPER);
   const result=await db.prepare('INSERT OR IGNORE INTO accounts (id,email,name,role,status,recruiter,password_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)').bind(id,email,name,'recruiter','pending',null,password,now,now).run();
   check(result.meta.changes===1,'Эта почта уже зарегистрирована. Войдите в аккаунт.',409);
   const user=await db.prepare('SELECT * FROM accounts WHERE id=?').bind(id).first();await audit(db,id,'registration_requested','account');return issueSession(request,db,user);
  }
  if(path==='/api/auth/login'&&request.method==='POST'){
   const email=emailValue(input.email);check(validEmail(email),'Проверьте почту',400);
   await rate(db,'login:'+ip,30,15*60000);await rate(db,'login-email:'+email,10,15*60000);
   const user=await db.prepare('SELECT * FROM accounts WHERE email=?').bind(email).first(),ok=await verifyPassword(input.password,user?.password_hash,env.AUTH_PEPPER);
   check(ok&&user,'Неверная почта или пароль',401);check(user.status!=='disabled','Доступ отключён. Обратитесь к администратору.',403);
   return issueSession(request,db,user);
  }
  if(path==='/api/auth/reset'&&request.method==='POST'){
   await rate(db,'reset:'+ip,8,HOUR);check(typeof input.token==='string'&&input.token.length===64&&validPassword(input.password),'Проверьте ссылку и новый пароль',400);
   const user=await db.prepare('SELECT * FROM accounts WHERE reset_hash=? AND reset_expires>?').bind(hash(input.token),Date.now()).first();check(user,'Ссылка восстановления недействительна или устарела',403);
   const password=await passwordHash(input.password,env.AUTH_PEPPER);
   const results=await db.batch([db.prepare('UPDATE accounts SET password_hash=?,reset_hash=NULL,reset_expires=NULL,updated_at=? WHERE id=? AND reset_hash=? AND reset_expires>?').bind(password,Date.now(),user.id,hash(input.token),Date.now()),db.prepare('DELETE FROM sessions WHERE account_id=?').bind(user.id)]);
   check(results[0].meta.changes===1,'Ссылка уже использована',409);await audit(db,user.id,'password_reset','account');return json({ok:true});
  }
  if(path==='/api/auth/logout'&&request.method==='POST'){
   const user=await session(request,db);check(user,'Войдите в аккаунт',401);check(request.headers.get('x-csrf-token')===user.csrf,'Обновите страницу',403);await db.prepare('DELETE FROM sessions WHERE token_hash=?').bind(user.token_hash).run();return json({ok:true},200,{'Set-Cookie':cookie(request,'',0)});
  }
  const user=await requireUser(request,db);
  if(path==='/api/knowledge'&&request.method==='GET')return json(await readKnowledge(db,user));
  if(path==='/api/knowledge/portraits'&&request.method==='POST'){check(user.role==='admin');await rate(db,'portraits:'+user.id,60,60000);return json(await writePortrait(db,user,input));}
  if(path==='/api/hrpp'){await rate(db,'hrpp:'+user.id,200,60000);return json(await hrppRoute(request,db,user,input));}
  if(path.startsWith('/api/huntflow/sync/')){
   check(user.role==='admin');await rate(db,'huntflow-sync:'+user.id,500,60000);
   const action=path.split('/').at(-1);let result;
   if(action==='status'&&request.method==='GET')result=await syncStatus(db,env.AUTH_PEPPER,env.HUNTFLOW_SCHEDULE_ID);
   else if(action==='configure'&&request.method==='POST')result=await configureSync(db,env.AUTH_PEPPER,user,input,{id:request.headers.get('oai-authenticated-user-id'),email:request.headers.get('oai-authenticated-user-email')});
   else if(action==='prepare'&&request.method==='POST')result=await prepareSync(db,env.AUTH_PEPPER);
   else if(action==='history'&&request.method==='POST')result=await prepareHistory(db,env.AUTH_PEPPER,input);
   else if(action==='step'&&request.method==='POST')result=await stepSync(db,env.AUTH_PEPPER,input.jobId);
   else if(action==='preview'&&request.method==='POST')result=await previewSync(db,env.AUTH_PEPPER,input.jobId);
   else if(action==='apply'&&request.method==='POST')result=await applySync(db,env.AUTH_PEPPER,user,input.jobId,input.initialApproval===true);
   else throw new AppError(404,'Маршрут не найден');
   return json(result);
  }
  if(path.startsWith('/api/huntflow/')){check(user.role==='admin');if(request.method==='POST')await rate(db,'huntflow:'+user.id,15,60000);const state=await loadState(db);return json(await huntflowRoute(path,input,request.method,db,env.AUTH_PEPPER,state.data,env.HUNTFLOW_SCHEDULE_ID));}
  if(path==='/api/auth/password'&&request.method==='POST'){
   await rate(db,'password:'+user.id,5,HOUR);check(validPassword(input.password),'Новый пароль: от 12 до 128 символов',400);check(await verifyPassword(input.currentPassword,user.password_hash,env.AUTH_PEPPER),'Текущий пароль неверный',401);
   const password=await passwordHash(input.password,env.AUTH_PEPPER);
   await db.batch([db.prepare('UPDATE accounts SET password_hash=?,updated_at=? WHERE id=?').bind(password,Date.now(),user.id),db.prepare('DELETE FROM sessions WHERE account_id=?').bind(user.id)]);return issueSession(request,db,user);
  }
  if(path==='/api/state'&&request.method==='GET'){const state=await loadState(db);return json({data:scopeState(state.data,user),revision:state.version,user:publicAccount(user)});}
  if(path==='/api/source'&&request.method==='GET'){check(user.role==='admin');return json({data:withCurrentBonusRates(initialState)});}
  if(path==='/api/state'&&request.method==='POST'){
   await rate(db,'write:'+user.id,120,60000);const state=await loadState(db);check(input.revision===state.version,'Данные изменились у другого участника. Обновите страницу и повторите действие.',409);
   const next=withCurrentBonusRates(applyOperations(state.data,user,input.operations));
   const result=await db.prepare('UPDATE workspace SET payload=?,version=version+1,updated_at=? WHERE id=? AND version=?').bind(JSON.stringify(next),Date.now(),'main',state.version).run();
   check(result.meta.changes===1,'Параллельное изменение. Обновите данные.',409);await audit(db,user.id,'records_updated',input.operations.map(o=>o.collection+':'+(o.id||'')).join(',').slice(0,1000));
   return json({data:scopeState(next,user),revision:state.version+1});
  }
  if(path==='/api/accounts'&&request.method==='GET'){
   check(user.role==='admin');const users=await db.prepare('SELECT id,email,name,role,status,recruiter,created_at,updated_at FROM accounts ORDER BY created_at DESC').all();return json({accounts:users.results});
  }
  if(path==='/api/accounts/update'&&request.method==='POST'){
   check(user.role==='admin');const target=await db.prepare('SELECT * FROM accounts WHERE id=?').bind(String(input.id||'')).first();check(target,'Аккаунт не найден',404);
   check(target.id!=='administrator'&&target.id!==user.id,'Главного администратора нельзя отключить или изменить',400);
   check(['active','pending','disabled'].includes(input.status)&&['recruiter','admin','hrpp','hrbp'].includes(input.role),'Проверьте роль и статус',400);
   const state=await loadState(db),recruiter=['recruiter','hrpp','hrbp'].includes(input.role)?String(input.recruiter||'')||null:null;
   if(input.status==='active'&&(['recruiter','hrbp'].includes(input.role)||recruiter))check(state.data.settings.team.some(t=>t.name===recruiter),'Выберите профиль сотрудника: он связывает вакансии, историю и задачи',400);
   if(input.status==='active'&&recruiter)check(!await db.prepare("SELECT id FROM accounts WHERE recruiter=? AND role IN ('recruiter','hrpp','hrbp') AND status=? AND id<>?").bind(recruiter,'active',target.id).first(),'Этот профиль уже привязан к другому аккаунту',409);
   const revoke=target.status==='active'||input.status!=='active';
   const updates=await db.batch([db.prepare("UPDATE accounts SET role=?,status=?,recruiter=?,updated_at=? WHERE id=? AND (? IS NULL OR ?<>'active' OR NOT EXISTS (SELECT 1 FROM accounts AS other WHERE other.recruiter=? AND other.role IN ('recruiter','hrpp','hrbp') AND other.status='active' AND other.id<>?))").bind(input.role,input.status,recruiter,Date.now(),target.id,recruiter,input.status,recruiter,target.id),db.prepare('DELETE FROM sessions WHERE account_id=? AND ?=1').bind(target.id,revoke?1:0)]);check(updates[0].meta.changes===1,'Профиль уже занят другим аккаунтом',409);
   await audit(db,user.id,'account_access_updated',target.id);return json({ok:true});
  }
  if(path==='/api/accounts/reset-link'&&request.method==='POST'){
   check(user.role==='admin');const target=await db.prepare('SELECT id FROM accounts WHERE id=?').bind(String(input.id||'')).first();check(target,'Аккаунт не найден',404);check(target.id!==user.id,'Смените свой пароль в профиле',400);
   const token=random();await db.prepare('UPDATE accounts SET reset_hash=?,reset_expires=?,updated_at=? WHERE id=?').bind(hash(token),Date.now()+HOUR,Date.now(),target.id).run();await audit(db,user.id,'reset_link_created',target.id);return json({url:url.origin+'/#reset='+token,expires:Date.now()+HOUR});
  }
  return json({error:'Маршрут не найден'},404);
 }catch(error){
  if(error instanceof AppError)return json({error:error.message},error.status);
  // Never return SQL text, password material, or request bodies to the browser.
  console.error('Recruiting API failure',error?.name||'Error');return json({error:'Не удалось выполнить действие. Повторите позже.'},500);
 }
}
