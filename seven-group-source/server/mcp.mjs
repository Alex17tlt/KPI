import { AppError, check } from './domain.mjs';
import { huntflowServiceStatus, inspectHuntflow, loadHuntflow } from './huntflow.mjs';
import { prepareSync, stepSync, previewSync, applySync, syncStatus } from './huntflow-sync.mjs';
const tools=[{name:'huntflow_connection_status',description:'Проверить подключение Хантфлоу, сохранённые связи и готовность ежедневного обновления Seven Group. Токены не возвращаются.',inputSchema:{type:'object',properties:{},additionalProperties:false},annotations:{readOnlyHint:true}},{name:'huntflow_inspect_source',description:'Прочитать реальные этапы Хантфлоу и обезличенный пример истории одной проверенной вакансии, чтобы настроить синхронизацию. Записи не изменяются.',inputSchema:{type:'object',properties:{vacancy_id:{type:'integer',minimum:1}},additionalProperties:false},annotations:{readOnlyHint:true}}];
for(const [name,description,readOnly,job] of [
 ['huntflow_sync_status','Статус обновления из Хантфлоу, дата последнего успешного переноса и ход текущего чтения.',true,false],
 ['huntflow_prepare_sync','Начать или продолжить чтение связанных вакансий Хантфлоу по конец предыдущего дня по Москве. Использует подтверждённые связи и этапы. Рабочие записи пока не изменяются.',false,false],
 ['huntflow_sync_step','Выполнить следующий ограниченный шаг чтения Хантфлоу. Повторять, пока статус не станет ready. Рабочие записи пока не изменяются.',false,true],
 ['huntflow_preview_update','Показать количества новых и изменённых записей, ручные значения, которые будут сохранены, и предупреждения.',true,true],
 ['huntflow_apply_update','Применить готовое обновление в Seven Group. Автоматически разрешено только после первого подтверждения администратором. Загружается история всех этапов. Ручные ИС и выплаты не заменяются.',false,true]
])tools.push({name,description,inputSchema:{type:'object',properties:job?{job_id:{type:'string',pattern:'^[a-f0-9]{24}$'}}:{},...(job?{required:['job_id']}:{}),additionalProperties:false},annotations:{readOnlyHint:readOnly,destructiveHint:false,idempotentHint:true}});
const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}});
export async function handleMcp(request,env){
 let message;try{
  check(!request.headers.get('origin')||request.headers.get('origin')===new URL(request.url).origin,'Запрос с другого сайта запрещён',403);
  check(Number(request.headers.get('content-length')||0)<=32000,'Запрос слишком большой',413);const body=await request.text();check(body.length<=32000,'Запрос слишком большой',413);message=JSON.parse(body);
  const result=value=>response({jsonrpc:'2.0',id:message.id??null,result:value});
  if(message.method==='server/discover')return result({supportedVersions:['2026-07-28'],capabilities:{tools:{}}});
  if(message.method==='initialize')return result({protocolVersion:message.params?.protocolVersion||'2026-07-28',capabilities:{tools:{}},serverInfo:{name:'seven-group-recruiting',version:'1.0.0'}});
  if(message.method==='notifications/initialized')return new Response(null,{status:202});
  if(message.method==='tools/list')return result({tools});
  check(message.method==='tools/call','Неизвестный метод',400);
  const id=request.headers.get('oai-authenticated-user-id'),email=request.headers.get('oai-authenticated-user-email')?.trim().toLowerCase();check(id&&email,'Требуется облачное подключение владельца',401);
  let admin=await env.DB.prepare('SELECT id FROM accounts WHERE email=? AND role=? AND status=?').bind(email,'admin','active').first();
  if(!admin){const {config}=await loadHuntflow(env.DB,env.AUTH_PEPPER);if(config?.cloudOwner?.id===id&&config.cloudOwner.email===email)admin=await env.DB.prepare('SELECT id FROM accounts WHERE id=? AND role=? AND status=?').bind(config.cloudOwner.accountId,'admin','active').first();}
  check(admin,'Инструменты интеграции доступны администратору',403);
  const name=message.params?.name,args=message.params?.arguments||{};let data;
  if(name==='huntflow_connection_status')data=await huntflowServiceStatus(env.DB,env.AUTH_PEPPER,env.HUNTFLOW_SCHEDULE_ID);
  else if(name==='huntflow_inspect_source')data=await inspectHuntflow(env.DB,env.AUTH_PEPPER,args.vacancy_id);
  else if(name==='huntflow_sync_status')data=await syncStatus(env.DB,env.AUTH_PEPPER,env.HUNTFLOW_SCHEDULE_ID);
  else if(name==='huntflow_prepare_sync')data=await prepareSync(env.DB,env.AUTH_PEPPER);
  else if(['huntflow_sync_step','huntflow_preview_update','huntflow_apply_update'].includes(name)){
   check(typeof args.job_id==='string'&&/^[a-f0-9]{24}$/.test(args.job_id),'Проверьте ID запуска',400);
   data=name==='huntflow_sync_step'?await stepSync(env.DB,env.AUTH_PEPPER,args.job_id):name==='huntflow_preview_update'?await previewSync(env.DB,env.AUTH_PEPPER,args.job_id):await applySync(env.DB,env.AUTH_PEPPER,admin,args.job_id,false);
  }else throw new AppError(400,'Неизвестный инструмент');
  return result({content:[{type:'text',text:JSON.stringify(data)}],isError:false});
 }catch(error){const text=error instanceof AppError?error.message:'Не удалось выполнить действие';return response({jsonrpc:'2.0',id:message?.id??null,result:{content:[{type:'text',text}],isError:true}},error instanceof AppError&&error.status===401?401:200);}
}
