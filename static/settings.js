'use strict';
// Settings use NEXUS' existing router, UI primitives and authenticated API.
const SETTINGS_ITEMS=[
 ['account','Аккаунт','Логин, почта, подписка','user'],
 ['privacy','Конфиденциальность','Кто видит профиль и может связаться','lock'],
 ['notifications','Уведомления','Сообщения, заявки, звонки и реакции','bell'],
 ['security','Безопасность','Пароль и выход с других устройств','shield'],
 ['blocks','Чёрный список','Управление заблокированными людьми','block'],
 ['appearance','Внешний вид','Цветовая тема приложения','theme']
];
const SETTINGS_ICONS={
 user:'<circle cx="12" cy="8" r="3.5"/><path d="M5 21v-2a7 7 0 0 1 14 0v2"/>',
 lock:'<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3"/>',
 bell:'<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/>',
 shield:'<path d="m12 2 9 4v6c0 5-4 8-9 10-5-2-9-5-9-10V6zM8 12l3 3 5-6"/>',
 block:'<circle cx="12" cy="12" r="9"/><path d="m6 6 12 12"/>',
 theme:'<path d="M12 3a9 9 0 1 0 9 9h-3a6 6 0 0 1-6-6z"/><path d="M16 3v4M14 5h4"/>'
};
function settingIcon(k){return '<span class="settings-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'+SETTINGS_ICONS[k]+'</svg></span>'}
const themeQuery=window.matchMedia('(prefers-color-scheme: light)');
let savedTheme='graphite';
function applyTheme(theme){savedTheme=['graphite','night','light','system'].includes(theme)?theme:'graphite';document.documentElement.dataset.theme=savedTheme==='system'?(themeQuery.matches?'light':'graphite'):savedTheme}
themeQuery.addEventListener?.('change',()=>{if(savedTheme==='system')applyTheme('system')});
const PRIV_LABELS={everyone:'Все пользователи',friends:'Только друзья',nobody:'Никто, кроме меня',mutual:'Друзья друзей'};
function privacyRow(k,text,val,opts=['everyone','friends','nobody']){return '<label class="setting-row"><span class="setting-label">'+esc(text)+'</span><select name="'+k+'" aria-label="'+esc(text)+'">'+opts.map(o=>'<option value="'+o+'" '+(val===o?'selected':'')+'>'+esc(k==='profile'?(o==='everyone'?'Открытый':'Закрытый'):PRIV_LABELS[o])+'</option>').join('')+'</select></label>'}
function settingsPanel(title,body,sub=''){return '<section class="panel settings-panel"><h2>'+esc(title)+'</h2>'+(sub?'<p class="settings-sub">'+esc(sub)+'</p>':'')+body+'</section>'}
function settingsSave(){return '<button type="submit" class="primary settings-save">Сохранить</button>'}
function settingSwitch(k,label,on,desc=''){return '<label class="setting-row"><span class="setting-label">'+esc(label)+(desc?'<small>'+esc(desc)+'</small>':'')+'</span><span class="switch-control"><input name="'+k+'" type="checkbox" '+(on?'checked':'')+'><span class="switch-track"></span></span></label>'}
function settingsLink(tab,name,sub,icon){return '<a data-nav class="settings-link" href="/settings?tab='+tab+'">'+settingIcon(icon)+'<span class="grow"><strong>'+esc(name)+'</strong><small>'+esc(sub)+'</small></span><span class="chevron">›</span></a>'}
async function settingsPage(token,q){
 const tab=q.get('tab')||'',d=await A('/settings');
 const meta=SETTINGS_ITEMS.find(x=>x[0]===tab);
 if(!meta){setContent(heading('Настройки','<a class="settings-back" data-nav href="/profile">‹ Профиль</a>')+'<section class="panel settings-account-card">'+avatar(me,'large')+'<div class="grow"><h2>'+esc(me.name)+'</h2><small>@'+esc(d.account.username)+'</small></div><a class="settings-edit" href="/profile/edit" data-nav>Изменить</a></section><section class="panel settings-menu">'+SETTINGS_ITEMS.map(x=>settingsLink(...x)).join('')+'</section><section class="panel settings-menu"><form method="post" action="/logout"><button type="submit" class="settings-logout">Выйти из аккаунта</button></form></section>',token);return}
 let html=heading(meta[1],'<a class="settings-back" data-nav href="/settings">‹ Настройки</a>');
 if(tab==='privacy'){
  const p=d.privacy,r=(k,label,opts)=>privacyRow(k,label,p[k],opts);
  html+='<form data-settings="privacy">'+settingsPanel('Мой профиль',r('profile','Тип профиля',['everyone','friends'])+r('age','Кто видит мой возраст')+r('city','Кто видит мой город')+r('friends','Кто видит список друзей')+r('music','Кто видит мою коллекцию')+r('posts','Кто видит мои публикации и фото')+r('online','Кто видит мой статус онлайн')+r('search','Кто может найти меня в поиске'),'Закрытый профиль скрывает личные данные и публикации от людей не из списка друзей. Статус онлайн настраивается отдельно. Опубликованные треки доступны всем в общей библиотеке.')+
  settingsPanel('Общение',r('messages','Кто может писать мне')+r('calls','Кто может звонить мне')+r('requests','Кто может отправлять заявки в друзья',['everyone','mutual','nobody'])+r('groups','Кто может добавлять меня в группы',['friends','nobody'])+r('comments','Кто может комментировать мои записи'),'Настройки применяются к личному общению и публикациям. Общие группы и сообщества работают по своим правилам.')+settingsSave()+'</form>';
 }else if(tab==='account'){
  html+=settingsPanel('Данные для входа','<form data-settings="account" class="form-grid"><label>Логин<input name="username" value="'+esc(d.account.username)+'" minlength="3" maxlength="24" required autocomplete="username"></label><label>Электронная почта<input type="email" name="email" value="'+esc(d.account.email)+'" maxlength="254" required autocomplete="email"></label><label>Текущий пароль для смены логина или почты<input name="password" type="password" autocomplete="current-password" maxlength="128"></label>'+settingSwitch('email_marketing','Новости по почте',d.account.email_marketing,'Согласие на рассылку. Сама рассылка пока не подключена.')+settingsSave()+'</form>');
 }else if(tab==='notifications'){
  const n=d.notifications;html+=settingsPanel('Новые события','<form data-settings="notifications">'+settingSwitch('messages','Сообщения',n.messages)+settingSwitch('friends','Заявки и принятие друзей',n.friends)+settingSwitch('activity','Лайки, комментарии и упоминания',n.activity)+settingSwitch('calls','Звонки и приглашения на просмотр',n.calls)+settingSwitch('groups','Приглашения в групповые чаты',n.groups)+settingsSave()+'</form>','Регулирует новые записи в центре уведомлений. Сообщения, заявки и входящие звонки продолжат поступать.');
 }else if(tab==='security'){
  html+=settingsPanel('Изменить пароль','<form data-settings="password" class="form-grid"><label>Текущий пароль<input name="current_password" type="password" autocomplete="current-password" required maxlength="128"></label><label>Новый пароль<input name="new_password" type="password" autocomplete="new-password" minlength="6" maxlength="128" required></label><label>Повтори новый пароль<input name="confirm_password" type="password" autocomplete="new-password" minlength="6" maxlength="128" required></label><small>Минимум 6 символов. Лучше использовать уникальный длинный пароль.</small>'+settingsSave()+'</form>','При смене пароля другие устройства будут разлогинены.')+settingsPanel('Другие устройства','<form data-settings="sessions" class="form-grid"><label>Подтверди пароль<input name="password" type="password" autocomplete="current-password" required maxlength="128"></label><button class="danger" type="submit">Выйти с других устройств</button></form>','Текущая сессия останется активной, остальные будут завершены.');
 }else if(tab==='blocks'){
  const rows=await A('/settings/blocks');
  html+=settingsPanel('Заблокированные пользователи',(rows.map(u=>'<div class="line">'+avatar(u)+'<div class="grow"><strong>'+esc(u.name)+'</strong><small>@'+esc(u.username)+'</small></div>'+btn('unblock-user','Разблокировать','data-id="'+u.id+'"')+'</div>').join('')||empty('Чёрный список пуст')),'Заблокированные люди не смогут писать, звонить и отправлять заявки. Дружба удаляется, переписка сохраняется. Общие группы и сообщества остаются доступными.')+
  settingsPanel('Добавить в чёрный список','<form class="search-form" data-settings="block-search"><input name="q" placeholder="Имя или логин" required><button>Найти</button></form><div id="block-search-results"></div>','Можно также заблокировать человека через меню его профиля или чата.');
 }else if(tab==='appearance'){
  html+=settingsPanel('Цветовая тема','<form data-settings="appearance"><div class="theme-grid">'+[['graphite','Графит'],['night','Ночная'],['light','Светлая'],['system','Как на устройстве']].map(([key,title])=>'<label class="theme-option"><input name="theme" type="radio" value="'+key+'" '+(key===d.theme?'checked':'')+'><span class="theme-preview '+key+'"><i></i><i></i><i></i></span><strong>'+esc(title)+'</strong></label>').join('')+'</div>'+settingsSave()+'</form>','Тема сохраняется в аккаунте.');
 }
 setContent(html,token)
}
document.addEventListener('submit',async e=>{
 const f=e.target.closest('form[data-settings]');if(!f)return;e.preventDefault();
 const kind=f.dataset.settings,b=f.querySelector('button[type=submit],button'),d=Object.fromEntries(new FormData(f));
 if(b)b.disabled=true;
 try{
  if(kind==='block-search'){
   const rows=await A('/people?q='+encodeURIComponent(d.q.trim()));
   $('block-search-results').innerHTML=rows.map(u=>'<div class="line">'+avatar(u)+'<div class="grow"><strong>'+esc(u.name)+'</strong><small>@'+esc(u.username)+'</small></div>'+btn('block-user','Заблокировать','data-id="'+u.id+'"','danger')+'</div>').join('')||empty('Никого не найдено');return;
  }
  if(kind==='notifications'){for(const input of f.querySelectorAll('input[type=checkbox]'))d[input.name]=input.checked}
  if(kind==='account')d.email_marketing=f.email_marketing.checked;
  if(kind==='sessions'&&!confirm('Завершить все другие сессии NEXUS?'))return;
  const r=await A('/settings/'+kind,['password','sessions'].includes(kind)?'POST':'PATCH',d);
  if(kind==='appearance'){applyTheme(d.theme);me.theme=d.theme}
  toast(kind==='sessions'?'Другие сессии завершены':'Настройки сохранены');
  if(r.reload){location.reload();return}
  if(kind==='account'||kind==='password'||kind==='sessions')f.querySelectorAll('input[type=password]').forEach(x=>x.value='');
 }catch(err){toast(err.message)}finally{if(b)b.disabled=false}
});
