'use strict';

// Shared tab behavior for the source picker and the four settings sections.
const plusUI = (() => {
  function tabs(list, change) {
    const buttons = Array.from(list.querySelectorAll('[role="tab"]'));
    const select = (index, focus = false) => {
      buttons.forEach((button, i) => {
        button.setAttribute('aria-selected', String(i === index));
        button.tabIndex = i === index ? 0 : -1;
        $(button.getAttribute('aria-controls')).hidden = i !== index;
      });
      if (focus) buttons[index].focus();
      change(index);
    };
    buttons.forEach((button, i) => {
      button.onclick = () => {
        if (button.getAttribute('aria-selected') !== 'true') select(i);
      };
      button.onkeydown = e => {
        const jump = {Home: 0, End: buttons.length - 1, ArrowRight: i + 1, ArrowLeft: i - 1};
        if (!Object.hasOwn(jump, e.key)) return;
        e.preventDefault();
        select((jump[e.key] + buttons.length) % buttons.length, true);
      };
    });
    select(0);
    return select;
  }

  const selectSource = tabs(document.querySelector('.source-select'), index => {
    $('refresh').hidden = index === 1;
    $('wxRefresh').hidden = index === 0;
    if (index === 1) wxDetect();
  });

  function detected({stores, processes}) {
    $('storeCount').textContent = num(stores.length);
    $('storeCount').hidden = false;
    $('processDot').classList.toggle('running', !!processes.length);
    $('processLabel').textContent = processes.length > 1
      ? 'QQ 正在运行 · ' + num(processes.length) + ' 个实例'
      : processes.length ? 'QQ 正在运行' : 'QQ 未运行';
    for (const el of $('stores').querySelectorAll('.meta small:first-of-type')) {
      el.title = el.textContent;
    }
    if (!stores.length) {
      $('stores').innerHTML = '<div class="source-empty">' + icon('hdd-stack')
        + '<div><strong>没有找到 QQ 消息库</strong><p>可手动选择 Tencent Files 或 QQ 账号目录。</p></div></div>';
    }
  }

  bind('detailsBtn', () => {
    const showing = $('qqDetails').hidden;
    $('qqDetails').hidden = !showing;
    $('detailsBtn').setAttribute('aria-expanded', String(showing));
    if (showing) $('qqDetails').scrollIntoView({block: 'nearest'});
  });

  // The same account picker is accessible from Home and the empty WeChat reader.
  function navigate(wechat) {
    const parent = wechat ? $('wxPicker') : $('wxSource');
    if ($('wxCard').parentElement !== parent) parent.append($('wxCard'));
    reader.classList.toggle('choosing', !$('workspace').hidden && $('readerTools').hidden);
    if (wechat) wxPlus.showPicker($('wxWorkspace').hidden);
  }

  // Keep a contact's fallback avatar recognizable across pages without loading an image.
  function tone(id) {
    let hash = 0;
    for (const ch of String(id)) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
    return ' tone-' + (hash % 5);
  }

  const reader = $('reader');
  reader.querySelector('h1').textContent = 'QQ 会话';
  $('title').insertAdjacentHTML('beforebegin', '<span class="choice-icon">' + icon('dialogue') + '</span>');
  $('resume').innerHTML = '继续阅读 QQ' + icon('arrow-right');
  $('readerEmpty').querySelector('h2').textContent = '尚未打开聊天档案';
  $('readerEmpty').querySelector('p').textContent = '选择本机 QQ 账号或打开记录文件，开始查找会话。';
  const start = document.createElement('div');
  start.className = 'actions';
  start.innerHTML = '<button class="soft" id="selectQQ">' + icon('person') + '选择本机账号</button>';
  start.append($('backHome'));
  $('readerEmpty').append(start);
  bind('selectQQ', () => {
    nav(false);
    selectSource(0, true);
    $('qqSource').scrollIntoView({block: 'nearest'});
  });

  $('findChat').type = $('q').type = 'search';
  $('q').placeholder = '搜索消息正文';
  $('q').insertAdjacentHTML('afterend', '<kbd>Ctrl F</kbd>');
  $('logpanel').querySelector('header').insertAdjacentHTML('beforeend',
    '<span class="local-status">' + icon('shield-lock') + '本地工作区</span>');

  const sections = Array.from($('settings').querySelectorAll('.settings-body'));
  const bar = document.createElement('div');
  bar.className = 'setting-tabs';
  bar.setAttribute('role', 'tablist');
  bar.setAttribute('aria-label', '设置分类');
  const tabBtns = [];
  sections.forEach((section, i) => {
    const tab = document.createElement('button');
    tab.id = 'sectionTab' + i;
    section.id = 'sectionPanel' + i;
    tab.textContent = section.querySelector('h2').textContent;
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-controls', section.id);
    section.setAttribute('role', 'tabpanel');
    section.setAttribute('aria-labelledby', tab.id);
    bar.append(tab);
    tabBtns.push(tab);
  });
  sections[0].before(bar);
  const activateTab = tabs(bar, i => {
    $('runtimeRefresh').hidden = i !== 0 || tabBtns[0].hidden;
    $('settings').scrollTop = 0;
  });
  window._shijianFilterSettingTabs = platform => {
    const plat = String(platform || '').toLowerCase();
    let firstVisible = -1;
    let activeHidden = false;
    sections.forEach((section, i) => {
      const only = (section.getAttribute('data-platform') || '').toLowerCase();
      const hide = Boolean(only && plat && only !== plat);
      tabBtns[i].hidden = hide;
      if (hide) {
        if (tabBtns[i].getAttribute('aria-selected') === 'true') activeHidden = true;
        section.hidden = true;
      } else if (firstVisible < 0) {
        firstVisible = i;
      }
    });
    if (tabBtns[0] && tabBtns[0].hidden && $('runtimeRefresh')) {
      $('runtimeRefresh').hidden = true;
    }
    if (activeHidden && firstVisible >= 0) {
      if (typeof activateTab === 'function') activateTab(firstVisible);
      else tabBtns[firstVisible].click();
    }
  };
  return {navigate, detected, tone};
})();
