(() => {
  'use strict';
  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => [...document.querySelectorAll(selector)];
  const AUTH_STATES = Object.freeze({ CHECKING: 'checking', UNAUTHENTICATED: 'unauthenticated', AUTHENTICATED: 'authenticated' });
  const state = { system: null, user: null, auth: AUTH_STATES.CHECKING };
  const labels = { 1: 'CRÍTICA', 2: 'ALTA', 3: 'NORMAL', 4: 'BAIXA' };
  // Códigos internos da API continuam em inglês; a interface mostra sempre o rótulo em português.
  const STATUS_LABELS = {
    ONLINE: 'ATIVO', LISTENING: 'ATIVO', OFFLINE: 'PARADO', STOPPED: 'PARADO', RUNNING: 'EM EXECUÇÃO',
    CONNECTED: 'CONECTADO', DISCONNECTED: 'DESCONECTADO', PAUSED: 'PAUSADO', OK: 'OK',
    WARNING: 'ATENÇÃO', CRITICAL: 'CRÍTICO', EMERGENCY: 'EMERGÊNCIA', ERROR: 'ERRO', INFO: 'INFORMAÇÃO',
    RECEIVED: 'RECEBIDO', VALIDATING: 'VALIDANDO', PROCESSING: 'PROCESSANDO', READY_TO_SEND: 'PRONTO PARA ENVIO',
    QUEUED: 'NA FILA', PENDING: 'PENDENTE', SENDING: 'ENVIANDO', SENT: 'ENVIADO', VALIDATED: 'VALIDADO',
    RETRY: 'NOVA TENTATIVA', RETRYING: 'NOVA TENTATIVA', CANCELLED: 'CANCELADO', COMPLETED: 'CONCLUÍDO',
    STARTED: 'INICIADO', SUCCESS: 'SUCESSO', FAILED: 'FALHOU', FAILURE: 'FALHA', DENIED: 'NEGADO',
    NO_TEST: 'SEM TESTE', NO_HANDSHAKE: 'SEM HANDSHAKE', AWAITING_KIT: 'AGUARDANDO KIT', NOT_CONFIGURED: 'NÃO CONFIGURADO', WIREGUARD_MISSING: 'WIREGUARD AUSENTE', UNSUPPORTED: 'NÃO SUPORTADO', NOT_INSTALLED: 'NÃO INSTALADO', STAGED: 'PREPARADO', CONFIGURED: 'CONFIGURADO',
  };
  const statusLabel = (code) => STATUS_LABELS[String(code || '')] || String(code || '—').replaceAll('_', ' ');

  // A interface é uma SPA local. A posição anterior nunca deve reaparecer após autenticação ou troca de seção.
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

  function scrollToTop() {
    window.scrollTo({ top: 0, left: 0, behavior: 'instant' });
    document.documentElement.scrollTop = 0;
    document.body.scrollTop = 0;
  }

  async function api(path, options = {}) {
    const response = await fetch(path, { credentials: 'same-origin', headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }, ...options });
    if (response.status === 204) return null;
    if (response.status === 401 && !path.startsWith('/api/auth/')) return sessionExpired();
    const payload = await response.json().catch(() => ({}));
    // Erros de validação (422) chegam como lista: mostra a mensagem de cada campo.
    const detail = Array.isArray(payload.detail) ? payload.detail.map(item => String(item.msg || '').replace(/^Value error, /, '')).join('; ') : payload.detail;
    if (!response.ok) throw new Error(detail || 'Não foi possível concluir a operação.');
    return payload;
  }

  // Sessão expirada (30 min) no meio do uso: volta ao login com aviso em vez de um alerta "Não autenticado".
  function sessionExpired() {
    document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
    replacePath('/');
    renderAuthScreen(true);
    showMessage('Sua sessão expirou. Entre novamente; o que não foi salvo precisa ser preenchido de novo.');
    return new Promise(() => {});
  }

  function showMessage(text, isError = true) {
    const message = $('#login-message');
    message.textContent = text;
    message.style.color = isError ? 'var(--red)' : 'var(--green)';
  }

  function escapeHtml(value) {
    return String(value ?? '—').replace(/[&<>'"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[c]));
  }

  function formatBytes(value) {
    const bytes = Number(value || 0);
    if (bytes < 1024) return `${bytes} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let n = bytes / 1024, i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
    return `${n.toFixed(n >= 10 ? 0 : 1)} ${units[i]}`;
  }

  // A cor vem do código interno; o texto, do rótulo em português (ou de um rótulo explícito).
  function badge(status, label) {
    const name = String(status || '—');
    return `<span class="badge ${name.toLowerCase()}">${escapeHtml(label || statusLabel(name))}</span>`;
  }

  function visiblePage(name) {
    scrollToTop();
    $$('.page').forEach(page => page.classList.toggle('active-page', page.id === `${name}-page`));
    $$('.nav-item').forEach(button => button.classList.toggle('active', button.dataset.page === name));
    const titles = { dashboard: ['OPERAÇÃO LOCAL', 'Dashboard'], monitoring: ['ESTUDOS RECEBIDOS', 'Monitoramento'], queue: ['STORE AND FORWARD', 'Fila de transmissão'], dicom: ['RECEPÇÃO DICOM', 'DICOM local'], modalities: ['NÓS REMOTOS', 'Modalidades'], worklist: ['HIS · RIS · MODALIDADES', 'Worklist'], vpn: ['TÚNEL SEGURO', 'VOXEL VPN'], destinations: ['TRANSMISSÃO SEGURA', 'VOXEL Cloud e destinos'], 'non-dicom': ['INTEGRAÇÃO', 'Non-DICOM Integration'], logs: ['OBSERVABILIDADE', 'Logs e auditoria'], settings: ['ADMINISTRAÇÃO', 'Configurações'] };
    $('#page-kicker').textContent = titles[name][0];
    $('#page-title').textContent = titles[name][1];
    ({ dashboard: loadDashboard, monitoring: loadStudies, queue: loadQueue, dicom: loadDicom, modalities: loadModalities, worklist: loadWorklist, vpn: loadVpn, destinations: loadDestinations, 'non-dicom': loadNonDicom, logs: loadLogs, settings: loadSettings }[name])?.();
    requestAnimationFrame(scrollToTop);
  }

  function renderAuthChecking() {
    state.auth = AUTH_STATES.CHECKING;
    state.user = null;
    $('#app-view').hidden = true;
    $('#login-view').hidden = false;
    $('#login-view').setAttribute('aria-busy', 'true');
    $('#auth-checking').hidden = false;
    $('#provision-form').hidden = true;
    $('#auth-form').hidden = true;
    scrollToTop();
  }

  function renderAuthScreen(provisioned) {
    state.auth = AUTH_STATES.UNAUTHENTICATED;
    window.clearInterval(state.sessionTimer);
    state.user = null;
    $('#app-view').hidden = true;
    $('#login-view').hidden = false;
    $('#login-view').setAttribute('aria-busy', 'false');
    $('#auth-checking').hidden = true;
    $('#provision-form').hidden = provisioned;
    $('#auth-form').hidden = !provisioned;
    $('#recovery-form').hidden = true;
    scrollToTop();
    if (provisioned) $('#username').focus();
  }

  function renderApplication(user) {
    state.auth = AUTH_STATES.AUTHENTICATED;
    state.user = user;
    $('#login-message').textContent = '';
    $('#login-view').hidden = true;
    $('#app-view').hidden = false;
    replacePath('/dashboard');
    scrollToTop();
    visiblePage('dashboard');
    window.setInterval(() => { $('#clock').textContent = new Date().toLocaleString('pt-BR'); }, 1000);
    // Volta ao login assim que a sessão expira, mesmo sem nenhuma ação na tela.
    window.clearInterval(state.sessionTimer);
    state.sessionTimer = window.setInterval(async () => {
      const response = await fetch('/api/auth/me', { credentials: 'same-origin' }).catch(() => null);
      if (response && response.status === 401) sessionExpired();
    }, 60000);
  }

  async function verifyBootstrap() {
    const bootstrap = await api('/api/auth/bootstrap-status');
    const versionLabel = document.getElementById('app-version');
    if (versionLabel && bootstrap.version) versionLabel.textContent = `v${bootstrap.version}`;
    renderAuthScreen(bootstrap.provisioned);
  }

  function replacePath(path) {
    if (location.pathname !== path) history.replaceState(null, '', path);
  }

  // Ícone da aba: "V" verde com o Router ativo, vermelho parado. Mesma regra do ícone da bandeja
  // (app/tray.py, tray_state): API respondendo, SCP DICOM escutando e Orthanc gravando.
  function trayState(health) {
    if (!health) return [false, 'Router parado (serviço sem resposta)'];
    if (health.dicom?.status !== 'ONLINE') return [false, 'Router parado (recepção DICOM desligada)'];
    if (health.orthanc?.status !== 'ONLINE') return [false, 'Router parado (Orthanc local indisponível)'];
    return [true, 'Router ativo'];
  }

  function showServiceState(health) {
    const [active, text] = trayState(health);
    $('#favicon').href = active ? '/assets/img/favicon-active.png' : '/assets/img/favicon-inactive.png';
    document.title = `${active ? '●' : '○'} VOXES ROUTER — ${text}`;
    const dot = $('#router-dot');
    if (dot) { dot.classList.toggle('online', active); dot.classList.toggle('offline', !active); dot.title = `VOXES PACS — ${text}`; }
  }

  async function pollServiceState() {
    const response = await fetch('/api/health', { credentials: 'same-origin', cache: 'no-store' }).catch(() => null);
    showServiceState(response && response.ok ? await response.json().catch(() => null) : null);
  }

  async function initialize() {
    renderAuthChecking();
    try {
      const user = await api('/api/auth/me');
      if (user.must_change_password) {
        replacePath('/');
        renderAuthScreen(true);
        $('#password-dialog').showModal();
      } else {
        renderApplication(user);
      }
    } catch (_) {
      // URLs administrativas não autenticadas retornam explicitamente à tela de login.
      replacePath('/');
      try {
        await verifyBootstrap();
      } catch (error) {
        $('#auth-checking').textContent = 'Não foi possível verificar o acesso local. Tente atualizar a página.';
        console.error(error);
      }
    }
  }

  async function loadDashboard() {
    try {
      state.system = await api('/api/system');
      const { health, queue } = state.system;
      $('#router-id').textContent = `Router ID: ${state.system.router_id}`;
      $('#router-status').textContent = `ROUTER ${statusLabel(health.router.status)}`;
      const cloud = health.cloud || {};
      // VOXEL CLOUD: verde só com destino habilitado e sucesso recente (ver HealthMonitor.cloud).
      const services = [['ROUTER', health.router.status], ['ORTHANC', health.orthanc.status], ['VOXEL CLOUD', cloud.status, `Último sucesso: ${formatUtc(cloud.last_success_at)}`, cloud.detail], ['DICOM SCP', health.dicom.status], ['NON-DICOM', health.non_dicom?.service || 'OFFLINE']];
      $('#health-cards').innerHTML = services.map(([name, value, extra, title]) => `<article class="health-card ${/OFFLINE|ERROR|DISCONNECTED/.test(value) ? 'error' : /WARNING/.test(value) ? 'warning' : ''}"${title ? ` title="${escapeHtml(title)}"` : ''}><p>${name}</p><strong><span class="status-dot ${/ONLINE|CONNECTED|LISTENING/.test(value) ? 'online' : ''}"></span> ${escapeHtml(statusLabel(value))}</strong>${extra ? `<small>${escapeHtml(extra)}</small>` : ''}</article>`).join('');
      const nonDicomStats = health.non_dicom?.stats || {};
      const metrics = [['RECEBIDOS', queue.received], ['PENDENTES', queue.pending], ['ENVIANDO', queue.sending], ['ENVIADOS', queue.sent], ['ERROS', queue.errors], ['AGUARDANDO NOVA TENTATIVA', queue.retry], ['NON-DICOM PENDENTES', nonDicomStats.pending || 0], ['NON-DICOM PROCESSANDO', nonDicomStats.processing || 0], ['NON-DICOM FALHOS', nonDicomStats.failed || 0]];
      $('#metric-cards').innerHTML = metrics.map(([name, value]) => `<article class="metric-card"><p>${name}</p><strong>${Number(value).toLocaleString('pt-BR')}</strong></article>`).join('');
      renderBacklog(health.queue);
      $('#access-warning').hidden = health.dicom.enabled_modalities !== 0;
      $('#network-health').innerHTML = Object.entries(health.network).map(([name, value]) => `<div class="health-row"><span>${escapeHtml({ local_network: 'REDE LOCAL', dns: 'DNS', internet: 'INTERNET' }[name] || name.replaceAll('_', ' ').toUpperCase())}</span><span class="${value !== 'OK' ? 'offline' : ''}">● ${escapeHtml(statusLabel(value))}</span></div>`).join('');
      const storage = health.storage;
      $('#storage-progress').style.width = `${storage.percent}%`;
      $('#storage-value').textContent = `${storage.percent.toFixed(1)}%`;
      $('#storage-detail').textContent = `${formatBytes(storage.used_bytes)} utilizados de ${formatBytes(storage.total_bytes)} · ${formatBytes(storage.free_bytes)} disponíveis` + (storage.accepting_c_store === false ? ' · RECEPÇÃO SUSPENSA: as modalidades reenviarão quando houver espaço' : '');
      $('#storage-status').textContent = statusLabel(storage.status);
      $('#storage-status').className = `badge ${storage.status.toLowerCase()}`;
    } catch (error) { console.error(error); }
  }

  // Datas do SQLite chegam em UTC ("AAAA-MM-DD HH:MM:SS"); exibe no fuso local.
  function formatUtc(value) {
    return value ? new Date(`${value.replace(' ', 'T')}Z`).toLocaleString('pt-BR') : 'nenhum';
  }

  function renderBacklog(backlog) {
    const target = $('#queue-backlog');
    if (!backlog) { target.textContent = '—'; target.classList.remove('alert'); return; }
    const pending = backlog.pending_count
      ? `${backlog.pending_count} pendente(s); o mais antigo aguarda há ${backlog.oldest_pending_minutes} min`
      : 'Nenhum envio pendente';
    const paused = backlog.paused_count ? ` · ${backlog.paused_count} pausado(s) pelo operador` : '';
    const alerts = backlog.alerts || [];
    // Mensagens vêm do backend; textContent evita interpretar HTML.
    const warning = alerts.map(alert => `ATENÇÃO: ${alert.message} (${alert.count} item(ns)) · `).join('');
    target.textContent = `${warning}${pending}${paused} · Último envio com sucesso: ${formatUtc(backlog.last_success_at)}`;
    target.classList.toggle('alert', alerts.length > 0);
  }

  async function loadStudies() {
    const rows = await api('/api/studies');
    $('#studies-table').innerHTML = rows.length ? rows.map(study => `<tr><td>${escapeHtml(study.received_at)}</td><td>${escapeHtml(study.patient_id || 'Sem ID')}<br><small>${study.patient_name ? 'Nome disponível localmente' : ''}</small></td><td>${escapeHtml(study.modalities_in_study)}</td><td title="${escapeHtml(study.study_instance_uid)}">${escapeHtml(study.study_instance_uid).slice(0, 22)}…</td><td>${formatBytes(study.total_bytes)}</td><td>${badge(study.status)}</td><td>${study.status === 'VALIDATED' ? '100%' : '—'}</td></tr>`).join('') : '<tr><td colspan="7" class="empty-cell">Nenhum estudo recebido.</td></tr>';
  }

  // Item enviado/validado ou cancelado não tem PAUSAR/RETOMAR: retomar reenviaria o estudo (a API também recusa).
  function queuePauseButton(item) {
    if (item.status === 'PAUSED') return `<button class="secondary" data-queue-action="resume" data-id="${item.id}">RETOMAR</button>`;
    if (['SENT', 'CANCELLED'].includes(item.status) || item.study_status === 'VALIDATED') return '';
    return `<button class="secondary" data-queue-action="pause" data-id="${item.id}">PAUSAR</button>`;
  }

  const VERIFY_LABELS = { CONFIRMED: ['ONLINE', 'CONFIRMADO'], PARTIAL: ['WARNING', 'INCOMPLETO'], NOT_FOUND: ['ERROR', 'NÃO ENCONTRADO'], UNSUPPORTED: ['NEUTRAL', 'SEM CONSULTA'], ERROR: ['WARNING', 'FALHA NA CONSULTA'] };

  function verifyCell(item) {
    if (!item.verify_status) return item.status === 'SENT' ? '<span class="badge neutral">SEM CONFERÊNCIA</span>' : '—';
    const [kind, label] = VERIFY_LABELS[item.verify_status] || ['NEUTRAL', item.verify_status];
    return `${badge(kind, label)}${item.verify_detail ? `<br><small>${escapeHtml(item.verify_detail)}</small>` : ''}`;
  }

  async function loadQueue() {
    const form = $('#queue-search');
    const params = new URLSearchParams();
    ['q', 'status_filter', 'verify'].forEach(key => { const value = form?.elements[key]?.value; if (value) params.set(key, value); });
    const rows = await api(`/api/queue/search?${params}`);
    $('#queue-table').innerHTML = rows.length ? rows.map(item => `<tr><td>${labels[item.priority]}</td><td title="${escapeHtml(item.study_instance_uid)}">${escapeHtml(item.patient_name)}<br><small>ID ${escapeHtml(item.patient_id)} · ${escapeHtml(item.modalities_in_study)} · ${item.instance_count} img</small></td><td>${escapeHtml(item.destination_name)}</td><td>${badge(item.status)}</td><td>${verifyCell(item)}</td><td>${item.attempt_count}</td><td>${item.last_error_code ? `${escapeHtml(item.last_error_code)}<br><small>${escapeHtml(item.last_error_message)}</small>` : ''}${['QUEUED', 'RETRY'].includes(item.status) ? `<br><small>Próxima: ${escapeHtml(formatUtc(item.next_attempt_at))}</small>` : ''}</td><td><div class="action-group"><button class="secondary" data-queue-details="${item.id}">DETALHES</button>${item.status === 'SENT' ? `<button class="secondary" data-queue-verify="${item.id}">VERIFICAR NO VOXEL</button>` : ''}${queuePauseButton(item)}<button class="secondary" data-queue-action="retry" data-id="${item.id}">REENVIAR</button><button class="secondary" data-queue-action="cancel" data-id="${item.id}">CANCELAR</button></div></td></tr>`).join('') : '<tr><td colspan="8" class="empty-cell">Nenhum envio encontrado.</td></tr>';
  }

  async function showQueueDetails(queueId) {
    const history = await api(`/api/queue/${queueId}/history`);
    const attempts = history.attempts.map(row => `<tr><td>${row.attempt_number}</td><td>${escapeHtml(formatUtc(row.started_at))}</td><td>${row.success === 1 ? badge('SUCCESS') : row.success === 0 ? badge('FAILED') : badge('SENDING', 'EM ANDAMENTO')}</td><td>${escapeHtml(row.error_code || '')}<br><small>${escapeHtml(row.error_message || '')}</small></td></tr>`).join('') || '<tr><td colspan="4" class="empty-cell">Nenhuma tentativa.</td></tr>';
    const transfers = history.transfers.filter(row => row.status === 'SUCCESS').map(row => `<li>${escapeHtml(formatUtc(row.completed_at))}: ${row.instances_sent} imagem(ns) aceitas por ${escapeHtml(row.remote_reference || 'destino')}</li>`).join('');
    openModal(`Envio #${queueId}`, `<div class="table-wrap"><table><thead><tr><th>#</th><th>Início</th><th>Resultado</th><th>Erro</th></tr></thead><tbody>${attempts}</tbody></table></div>${transfers ? `<p class="helper">Envios aceitos pelo destino:</p><ul>${transfers}</ul>` : ''}`, async () => {});
  }

  async function loadNonDicom() {
    try {
      const [status, config, queue, history] = await Promise.all([api('/api/non-dicom/status'), api('/api/non-dicom/config'), api('/api/non-dicom/queue'), api('/api/non-dicom/history')]);
      const values = [['SERVIÇO', status.service], ['DIRETÓRIO', status.directory], ['VOXEL PACS', status.voxel_pacs], ['PROCESSADOR', status.processor]];
      $('#non-dicom-health').innerHTML = values.map(([name, value]) => `<article class="health-card ${/OFFLINE|ERROR|DISCONNECTED/.test(value) ? 'error' : ''}"><p>${name}</p><strong><span class="status-dot ${/ONLINE|OK|CONFIGURED/.test(value) ? 'online' : ''}"></span> ${escapeHtml(statusLabel(value))}</strong></article>`).join('');
      const stats = status.stats || {};
      $('#non-dicom-metrics').innerHTML = [['RECEBIDOS', stats.received], ['PENDENTES', stats.pending], ['PROCESSANDO', stats.processing], ['CONCLUÍDOS', stats.completed], ['FALHOS', stats.failed], ['NOVA TENTATIVA', stats.retry]].map(([name, value]) => `<article class="metric-card"><p>${name}</p><strong>${Number(value || 0).toLocaleString('pt-BR')}</strong></article>`).join('');
      $('#non-dicom-details').innerHTML = [['Diretório raiz', status.directory === 'OK' ? config.root_path || 'Padrão ProgramData' : 'Erro de diretório'], ['Última sincronização', status.last_synchronization || '—'], ['Último arquivo recebido', status.last_file_received || '—'], ['Último processamento', status.last_processing || '—']].map(([key, value]) => `<div><dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value)}</dd></div>`).join('');
      const form = $('#non-dicom-config');
      for (const [key, value] of Object.entries(config)) { if (form.elements[key] && key !== 'voxel_pacs_token') form.elements[key].type === 'checkbox' ? form.elements[key].checked = Boolean(value) : form.elements[key].value = value ?? ''; }
      $('#non-dicom-queue-table').innerHTML = queue.length ? queue.map(row => `<tr><td>${badge(row.status)}</td><td>${escapeHtml(row.patient_id)}</td><td>${escapeHtml(row.accession_number)}</td><td>${escapeHtml(row.file_name)}</td><td>${escapeHtml(row.modality)}</td><td>${row.attempt_count}</td><td>${escapeHtml(row.last_error || '—')}</td><td><div class="action-group"><button class="secondary" data-non-dicom-xml="${escapeHtml(row.id)}">VER XML</button><button class="secondary" data-non-dicom-folder="${escapeHtml(row.id)}">ABRIR PASTA</button><button class="secondary" data-non-dicom-retry="${escapeHtml(row.id)}">REPROCESSAR</button></div></td></tr>`).join('') : '<tr><td colspan="8" class="empty-cell">Nenhuma tarefa pendente.</td></tr>';
      $('#non-dicom-history-table').innerHTML = history.length ? history.map(row => `<tr><td>${badge(row.status)}</td><td>${escapeHtml(row.accession_number)}</td><td>${escapeHtml(row.file_name)}</td><td>${escapeHtml(row.completed_at || '—')}</td></tr>`).join('') : '<tr><td colspan="4" class="empty-cell">Nenhum processamento concluído.</td></tr>';
    } catch (error) { console.error(error); }
  }

  async function loadDicom() {
    const [config, health] = await Promise.all([api('/api/settings/dicom'), api('/api/dicom')]);
    // Nunca mostra 0.0.0.0: com escuta em todas as interfaces, lista os IPv4 da LAN (sem loopback, APIPA e VPN).
    const ips = health.bind_host && health.bind_host !== '0.0.0.0' ? [health.bind_host] : (health.local_ipv4 || []);
    $('#dicom-ae').textContent = config.ae_title;
    $('#dicom-port').textContent = config.port;
    $('#dicom-ips').innerHTML = ips.length ? ips.map(escapeHtml).join('<br>') : 'Não identificado — verifique a conexão de rede';
    $('#dicom-state').innerHTML = badge(health.status);
    const ipLines = ips.length ? ips.map(ip => `IP: ${ip}`).join('\n') : 'IP: não identificado (verifique a rede)';
    $('#dicom-copy').textContent = `AE Title: ${config.ae_title}\n${ipLines}\nPorta: ${config.port}`;
    $('#outbound-ae-form').elements.outbound_ae_title.value = config.outbound_ae_title || '';
  }

  const attemptReasons = { UNKNOWN_NODE: 'Envio recusado: não cadastrada', ECHO_ONLY: 'C-ECHO respondido (origem não cadastrada)', CALLED_AE: 'Called AE incorreto' };

  // Explica a tentativa: AE diferente do cadastrado para o mesmo IP, ou Called AE que não é o do Router.
  function attemptHint(row, routerAe) {
    if (row.reason === 'CALLED_AE') {
      const worklist = /worklist|mwl/i.test(`${row.called_ae} ${row.calling_ae}`) ? ` Para usar a worklist do Router, configure no equipamento o servidor de worklist com AE ${routerAe || 'do Router'} e cadastre o AE da worklist na modalidade.` : '';
      return `O equipamento chamou "${row.called_ae}". Para enviar exames, configure o destino com AE ${routerAe || 'do Router'}.${worklist}`;
    }
    const nodes = row.ip_registered_as || [];
    if (!nodes.length) return '';
    return nodes.map(node => `Este IP está cadastrado em ${node.name} com AE "${node.ae_title}"${node.enabled ? '' : ' (desabilitada)'}, mas o equipamento chamou como "${row.calling_ae}".`).join(' ');
  }

  function attemptActions(row) {
    const discard = `<button class="secondary" data-attempt-discard="${row.id}">DESCARTAR</button>`;
    if (row.reason === 'CALLED_AE') return discard;
    const fixes = (row.ip_registered_as || []).map(node => `<button class="primary" data-attempt-fix="${row.id}" data-node-id="${node.id}" data-node-name="${escapeHtml(node.name)}" data-ae="${escapeHtml(row.calling_ae)}">USAR ESTE AE EM ${escapeHtml(node.name)}</button>`).join('');
    const register = `<button class="${fixes ? 'secondary' : 'primary'}" data-attempt-register="${row.id}" data-ae="${escapeHtml(row.calling_ae)}" data-ip="${escapeHtml(row.source_ip)}">CADASTRAR${fixes ? ' NOVA' : ''}</button>`;
    return fixes + register + discard;
  }

  async function loadModalities() {
    const [rows, access] = await Promise.all([api('/api/modalities'), api('/api/dicom/access'), ensureModalityCodes()]);
    state.modalities = rows;
    $('#modalities-warning').hidden = access.nodes.enabled > 0;
    $('#modalities-table').innerHTML = rows.length ? rows.map(row => `<tr><td>${escapeHtml(row.name)}</td><td>${escapeHtml(row.ae_title)}</td><td>${escapeHtml(row.host)}</td><td>${escapeHtml(row.modality)}</td><td>${escapeHtml(row.location)}</td><td>${badge(row.enabled ? 'ONLINE' : 'PAUSED', row.enabled ? 'HABILITADA' : 'DESABILITADA')}</td><td><div class="action-group"><button class="secondary" data-node-edit="${row.id}">EDITAR</button><button class="secondary" data-node-toggle="${row.id}">${row.enabled ? 'DESABILITAR' : 'HABILITAR'}</button><button class="secondary" data-node-delete="${row.id}">EXCLUIR</button></div></td></tr>`).join('') : '<tr><td colspan="7" class="empty-cell">Nenhuma modalidade cadastrada.</td></tr>';
    const until = access.learning_mode_until;
    $('#learning-status').textContent = until ? `LIGADO ATÉ ${formatUtc(until)}` : 'DESLIGADO';
    $('#learning-status').className = `badge ${until ? 'warning' : 'neutral'}`;
    $('#attempts-table').innerHTML = access.attempts.length ? access.attempts.map(row => `<tr><td>${escapeHtml(row.calling_ae)}</td><td>${escapeHtml(row.source_ip)}</td><td>${escapeHtml(row.called_ae)}</td><td>${escapeHtml(attemptReasons[row.reason] || row.reason)}${attemptHint(row, access.router_ae_title) ? `<br><small>${escapeHtml(attemptHint(row, access.router_ae_title))}</small>` : ''}</td><td>${row.attempt_count}</td><td>${escapeHtml(formatUtc(row.last_seen_at))}</td><td><div class="action-group">${attemptActions(row)}</div></td></tr>`).join('') : `<tr><td colspan="7" class="empty-cell">${until ? 'Aguardando tentativas de envio. Peça para a modalidade enviar um exame de teste.' : 'Nenhuma recusa registrada.'}</td></tr>`;
  }

  // Select de modalidade a partir da lista DICOM do backend; valor antigo fora da lista continua visível.
  async function ensureModalityCodes() {
    if (!state.modalityCodes) state.modalityCodes = await api('/api/dicom/modality-codes');
    return state.modalityCodes;
  }

  function modalitySelect(current) {
    const codes = state.modalityCodes || [];
    const selected = String(current || '');
    const legacy = selected && !codes.some(item => item.code === selected) ? `<option value="${escapeHtml(selected)}" selected>${escapeHtml(selected)} (valor antigo, fora da lista DICOM)</option>` : '';
    const options = codes.map(item => `<option value="${escapeHtml(item.code)}" ${item.code === selected ? 'selected' : ''}>${escapeHtml(item.code)} · ${escapeHtml(item.label)}</option>`).join('');
    return `<select name="modality" required><option value="" ${selected ? '' : 'selected'} disabled>Selecione…</option>${legacy}${options}</select>`;
  }

  // Campos do cadastro/edição de modalidade; `row` preenche os valores atuais na edição.
  function modalityFields(row = {}) {
    const value = field => (row[field] === null || row[field] === undefined ? '' : escapeHtml(row[field]));
    const enabled = row.id === undefined || row.enabled ? 'checked' : '';
    return `<label>Nome<input name="name" value="${value('name')}" required></label><label>Descrição<input name="description" value="${value('description')}"></label><label>AE Title (envio de exames)<input name="ae_title" value="${value('ae_title')}" maxlength="16" required></label><label>AE da worklist (opcional, se o equipamento consulta a worklist com outro AE)<input name="worklist_ae_title" value="${value('worklist_ae_title')}" maxlength="16"></label><label>IP ou faixa CIDR da modalidade<input name="host" value="${value('host')}" placeholder="192.168.0.50 ou 192.168.0.0/24" required></label><label>Porta da modalidade (devolução da confirmação de armazenamento)<input name="port" type="number" value="${row.port ?? 104}" min="1" max="65535" required></label><label>Modalidade${modalitySelect(row.modality)}</label><label>Fabricante<input name="manufacturer" value="${value('manufacturer')}"></label><label>Localização<input name="location" value="${value('location')}"></label><label class="checkbox-label"><input name="enabled" type="checkbox" ${enabled}> Ativa (habilitada para enviar exames)</label>`;
  }

  async function onModalitiesClick(event) {
    const data = event.target.dataset;
    try {
      if (data.nodeEdit) {
        const row = state.modalities.find(item => String(item.id) === data.nodeEdit);
        if (!row) return;
        openModal(`Editar modalidade ${row.name}`, modalityFields(row), async values => {
          values.port = Number(values.port);
          await api(`/api/modalities/${row.id}`, { method: 'PUT', body: JSON.stringify(values) });
          await loadModalities();
        });
        return;
      } else if (data.nodeToggle) {
        const row = state.modalities.find(item => String(item.id) === data.nodeToggle);
        const payload = { name: row.name, description: row.description, ae_title: row.ae_title, host: row.host, port: row.port, modality: row.modality, manufacturer: row.manufacturer, location: row.location, enabled: !row.enabled, worklist_ae_title: row.worklist_ae_title };
        await api(`/api/modalities/${row.id}`, { method: 'PUT', body: JSON.stringify(payload) });
      } else if (data.nodeDelete) {
        if (!confirm('Excluir esta modalidade? Ela deixará de poder enviar exames.')) return;
        await api(`/api/modalities/${data.nodeDelete}`, { method: 'DELETE' });
      } else if (data.attemptDiscard) {
        await api(`/api/dicom/attempts/${data.attemptDiscard}`, { method: 'DELETE' });
      } else if (data.attemptFix) {
        if (!confirm(`Trocar o AE Title de ${data.nodeName} para "${data.ae}"? A partir daí, só esse AE (com o IP cadastrado) poderá enviar exames por essa modalidade.`)) return;
        await api(`/api/dicom/attempts/${data.attemptFix}/register`, { method: 'POST', body: JSON.stringify({ node_id: Number(data.nodeId) }) });
      } else if (data.attemptRegister) {
        openModal(`Cadastrar ${data.ae} (${data.ip})`, `<p>A modalidade passará a poder enviar exames a partir deste IP.</p><label>Nome<input name="name" required></label><label>Modalidade${modalitySelect('')}</label><label>Localização<input name="location"></label><label>Porta da modalidade (devolução da confirmação de armazenamento)<input name="port" type="number" value="104" min="1" max="65535" required></label>`, async values => {
          values.port = Number(values.port);
          await api(`/api/dicom/attempts/${data.attemptRegister}/register`, { method: 'POST', body: JSON.stringify(values) });
          await loadModalities();
        });
        return;
      } else {
        return;
      }
      await loadModalities();
    } catch (error) { alert(error.message); }
  }

  const echoErrors = { DESTINATION_REJECTED: 'recusado pelo destino (verifique o AE de saída cadastrado na célula)', DESTINATION_UNAVAILABLE: 'sem resposta (rede/VPN)', DESTINATION_ECHO_FAILED: 'resposta com falha', OUTBOUND_AE_NOT_CONFIGURED: 'AE de saída não configurado' };

  function echoCell(row) {
    if (row.kind !== 'DICOM') return '—';
    if (!row.echo_status) return '<span class="badge neutral">NUNCA TESTADO</span>';
    const when = escapeHtml(formatUtc(row.echo_at));
    if (row.echo_status === 'SUCCESS') return row.echo_valid ? `<span class="badge online">SUCESSO</span> ${when}` : `<span class="badge warning">REFAZER</span> ${when}<br><small>configuração mudou: teste de novo</small>`;
    return `<span class="badge error">FALHOU</span> ${when}<br><small>${escapeHtml(echoErrors[row.echo_error] || row.echo_error || '')}</small>`;
  }

  // Tipos não DICOM (DICOMWEB/CLOUD) não têm envio implementado: só podem ser excluídos.
  function destinationButtons(row) {
    const echo = `<button class="secondary" data-destination-echo="${row.id}">TESTAR C-ECHO</button>`;
    return echo + (row.enabled ? `<button class="secondary" data-destination-pause="${row.id}">PAUSAR</button>` : `<button class="primary" data-destination-enable="${row.id}" ${row.echo_valid ? '' : 'disabled title="Execute TESTAR C-ECHO com sucesso antes de habilitar"'}>HABILITAR</button>`);
  }

  async function loadDestinations() {
    const rows = await api('/api/destinations');
    state.destinations = rows;
    $('#destinations-table').innerHTML = rows.length ? rows.map(row => `<tr><td>${escapeHtml(row.name)}</td><td>${escapeHtml(row.kind)}</td><td>${escapeHtml(row.kind === 'DICOM' ? `${row.ae_title}@${row.host}:${row.port}` : row.endpoint)}${row.kind === 'DICOM' ? `<br><small>AE de saída: ${escapeHtml(row.outbound_ae_title || 'não configurado')}</small>` : ''}</td><td>${row.tls_enabled ? badge('TLS') : '—'}</td><td>${labels[row.priority]}</td><td>${echoCell(row)}</td><td>${row.kind === 'DICOM' ? badge(row.enabled ? 'ONLINE' : 'PAUSED') : badge('NEUTRAL', 'NÃO SUPORTADO')}</td><td><div class="action-group">${row.kind === 'DICOM' ? destinationButtons(row) : ''}<button class="secondary" data-destination-delete="${row.id}">EXCLUIR</button></div></td></tr>`).join('') : '<tr><td colspan="8" class="empty-cell">Nenhum destino configurado. Estudos permanecerão em armazenamento local até o provisionamento.</td></tr>';
  }

  async function onDestinationsClick(event) {
    const button = event.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    try {
      if (data.destinationEcho) {
        button.disabled = true;
        button.textContent = 'TESTANDO…';
        const result = await api(`/api/destinations/${data.destinationEcho}/echo`, { method: 'POST' });
        if (result.echo_status !== 'SUCCESS') alert(`C-ECHO falhou: ${echoErrors[result.echo_error] || result.echo_error}`);
      } else if (data.destinationEnable) {
        await api(`/api/destinations/${data.destinationEnable}/enable`, { method: 'POST' });
      } else if (data.destinationPause) {
        await api(`/api/destinations/${data.destinationPause}/pause`, { method: 'POST' });
      } else if (data.destinationDelete) {
        if (!confirm('Excluir este destino?')) return;
        await api(`/api/destinations/${data.destinationDelete}`, { method: 'DELETE' });
      } else {
        return;
      }
    } catch (error) {
      alert(error.message);
    }
    await loadDestinations();
  }

  const VPN_HINTS = {
    WIREGUARD_MISSING: 'Instale o WireGuard for Windows (o instalador do Router faz isso) e recarregue.',
    NOT_CONFIGURED: 'Gere as chaves desta máquina e envie a chave pública ao VOXEL.',
    AWAITING_KIT: 'Aguardando o kit do VOXEL. Quando receber, preencha o formulário ao lado.',
    NO_HANDSHAKE: 'Serviço ativo, mas sem handshake: confira a saída UDP para o endpoint e se o VOXEL já cadastrou esta chave pública.',
    OFFLINE: 'Túnel parado ou sem handshake há mais de 10 minutos.',
    WARNING: 'Último handshake há mais de 3 minutos.',
    ONLINE: 'Túnel ativo.',
  };

  async function loadVpn() {
    const vpn = await api('/api/vpn');
    state.vpn = vpn;
    $('#vpn-public-key').textContent = vpn.public_key || '—';
    $('#vpn-generate').hidden = Boolean(vpn.public_key);
    $('#vpn-rotate').hidden = !vpn.public_key;
    $('#vpn-copy').disabled = !vpn.public_key;
    const handshake = vpn.last_handshake_at ? `${escapeHtml(vpn.last_handshake_at)} UTC (há ${vpn.handshake_age_seconds}s)` : '—';
    $('#vpn-status').innerHTML = `<p>${badge(vpn.status)} <small>${escapeHtml(VPN_HINTS[vpn.status] || '')}</small></p><p>Serviço: ${badge(vpn.service)} · Último handshake: ${handshake}</p>` + (vpn.kit ? `<p><small>Endpoint ${escapeHtml(vpn.kit.endpoint)} · endereço ${escapeHtml(vpn.kit.address)} · destino ${escapeHtml(vpn.kit.called_ae)}@${escapeHtml(vpn.kit.destination_host)}:${vpn.kit.destination_port}</small></p>` : '');
    if (vpn.kit) {
      const form = $('#vpn-kit-form');
      for (const [name, value] of Object.entries(vpn.kit)) if (form.elements[name]) form.elements[name].value = value;
    }
  }

  function bindVpn() {
    $('#vpn-generate').addEventListener('click', () => api('/api/vpn/keys', { method: 'POST', body: JSON.stringify({ rotate: false }) }).then(loadVpn).catch(error => alert(error.message)));
    $('#vpn-rotate').addEventListener('click', () => {
      if (!confirm('Trocar as chaves derruba o túnel até o VOXEL cadastrar a nova chave pública. Continuar?')) return;
      api('/api/vpn/keys', { method: 'POST', body: JSON.stringify({ rotate: true }) }).then(loadVpn).catch(error => alert(error.message));
    });
    $('#vpn-copy').addEventListener('click', () => navigator.clipboard.writeText(state.vpn?.public_key || '').then(() => alert('Chave pública copiada.')));
    $('#vpn-remove').addEventListener('click', () => {
      if (!confirm('Remover o túnel VOXELVPN? O destino VOXEL será pausado.')) return;
      api('/api/vpn/tunnel', { method: 'DELETE' }).then(loadVpn).catch(error => alert(error.message));
    });
    $('#vpn-kit-form').addEventListener('submit', event => {
      event.preventDefault();
      const form = new FormData(event.target);
      const body = Object.fromEntries(form.entries());
      for (const key of ['keepalive', 'destination_port']) body[key] = Number(body[key]);
      api('/api/vpn/kit', { method: 'POST', body: JSON.stringify(body) })
        .then(() => { alert('Kit aplicado. O destino VOXEL foi criado PAUSADO: execute TESTAR C-ECHO em VOXEL Cloud e destinos.'); return loadVpn(); })
        .catch(error => alert(error.message));
    });
  }

  async function loadLogs() {
    const [logs, audit] = await Promise.all([api('/api/logs'), api('/api/audit')]);
    $('#logs-table').innerHTML = logs.length ? logs.map(row => `<tr><td>${escapeHtml(row.created_at)}</td><td>${escapeHtml(row.category)}</td><td>${badge(row.severity)}</td><td>${escapeHtml(row.code)}</td><td>${escapeHtml(row.message)}</td></tr>`).join('') : '<tr><td colspan="5" class="empty-cell">Nenhum evento registrado.</td></tr>';
    $('#audit-table').innerHTML = audit.length ? audit.map(row => `<tr><td>${escapeHtml(row.created_at)}</td><td>${escapeHtml(row.action)}</td><td>${escapeHtml(row.entity_type)}</td><td>${badge(row.result)}</td></tr>`).join('') : '<tr><td colspan="4" class="empty-cell">Nenhum evento de auditoria.</td></tr>';
  }

  async function loadSettings() {
    const [system, storage] = await Promise.all([api('/api/settings/system'), api('/api/settings/storage')]);
    const sys = $('#settings-system'); const st = $('#settings-storage');
    sys.elements.equipment_name.value = system.equipment_name || '';
    sys.elements.timezone.value = system.timezone || 'America/Sao_Paulo';
    st.elements.retention_hours.value = storage.retention_hours || 168;
    st.elements.auto_delete.checked = Boolean(storage.auto_delete);
    await loadDiagnostics();
  }

  const DIAGNOSTIC_DELIVERY = { SAME: 'mesma associação', NEW: 'nova associação' };

  async function loadDiagnostics() {
    const [overview, modalities, destinations] = await Promise.all([api('/api/diagnostics'), api('/api/modalities'), api('/api/destinations')]);
    const form = $('#settings-commitment');
    form.elements.storage_commitment_enabled.checked = Boolean(overview.storage_commitment.enabled);
    form.elements.storage_commitment_reply.value = overview.storage_commitment.reply;
    $('#commitment-state').innerHTML = !overview.scp_running ? badge('OFFLINE', 'ESCUTA DICOM PARADA') : overview.storage_commitment.active ? badge('ONLINE', 'ATIVA') : badge('PAUSED', 'DESLIGADA');
    $('#diagnostic-modality').innerHTML = modalities.length ? modalities.map(row => `<option value="${row.id}">${escapeHtml(row.name)} · ${escapeHtml(row.ae_title)} @ ${escapeHtml(row.host)}:${row.port}</option>`).join('') : '<option value="">Nenhuma modalidade cadastrada</option>';
    const dicomDestinations = destinations.filter(row => row.kind === 'DICOM');
    $('#diagnostic-destination').innerHTML = dicomDestinations.length ? dicomDestinations.map(row => `<option value="${row.id}">${escapeHtml(row.name)} · ${escapeHtml(row.ae_title)}@${escapeHtml(row.host)}:${row.port}</option>`).join('') : '<option value="">Nenhum destino DICOM</option>';
    $('#commitments-table').innerHTML = overview.commitments.length ? overview.commitments.map(row => `<tr><td>${escapeHtml(formatUtc(row.created_at))}</td><td>${escapeHtml(row.calling_ae)}</td><td>${escapeHtml(row.source_ip)}</td><td>${row.requested_count - row.failed_count}/${row.requested_count}</td><td>${badge(row.status)}${row.delivery ? `<br><small>${escapeHtml(DIAGNOSTIC_DELIVERY[row.delivery] || row.delivery)}</small>` : ''}${row.error ? `<br><small>${escapeHtml(row.error)}</small>` : ''}</td></tr>`).join('') : '<tr><td colspan="5" class="empty-cell">Nenhuma confirmação de armazenamento pedida ainda.</td></tr>';
  }

  async function runDiagnostic(label, request) {
    const output = $('#diagnostic-result');
    output.innerHTML = `${badge('SENDING', 'TESTANDO')} ${escapeHtml(label)}…`;
    try {
      const result = await request();
      const ok = result.ok ?? result.echo_status === 'SUCCESS';
      const message = result.message || (ok ? 'C-ECHO com sucesso' : `C-ECHO falhou: ${result.echo_error || ''}`);
      output.innerHTML = `${badge(ok ? 'SUCCESS' : 'FAILED')} <strong>${escapeHtml(label)}</strong>: ${escapeHtml(message)}${result.elapsed_ms !== undefined ? ` <small>(${result.elapsed_ms} ms)</small>` : ''}`;
    } catch (error) {
      output.innerHTML = `${badge('FAILED')} <strong>${escapeHtml(label)}</strong>: ${escapeHtml(error.message)}`;
    }
  }

  // --- Worklist ---------------------------------------------------------------------------
  const WORKLIST_STATUS = { SCHEDULED: ['QUEUED', 'AGENDADO'], IN_PROGRESS: ['SENDING', 'EM ANDAMENTO'], COMPLETED: ['SENT', 'CONCLUÍDO'], DISCONTINUED: ['WARNING', 'INTERROMPIDO'], CANCELLED: ['CANCELLED', 'CANCELADO'] };
  const WORKLIST_SOURCE = { MANUAL: 'Manual', HL7: 'HL7 (HIS/RIS)', MWL: 'Worklist de origem' };
  const HL7_FIELDS = { accession: 'Accession number', modality: 'Modalidade', station_ae: 'AE da estação', scheduled: 'Data/hora agendada', study_uid: 'Study Instance UID' };
  const formatDa = (da, tm) => da ? `${da.slice(6, 8)}/${da.slice(4, 6)}/${da.slice(0, 4)}${tm ? ` ${tm.slice(0, 2)}:${tm.slice(2, 4) || '00'}` : ''}` : '—';
  const formatPn = (pn) => String(pn || '').split('^').filter(Boolean).join(' ');

  async function loadWorklist() {
    await ensureModalityCodes().catch(() => null);
    const filter = $('#worklist-filter');
    if (!filter.elements.date_from.value) filter.elements.date_from.value = new Date().toISOString().slice(0, 10);
    if (!filter.elements.modality.options.length) filter.elements.modality.innerHTML = `<option value="">Todas</option>${(state.modalityCodes || []).map(item => `<option value="${escapeHtml(item.code)}">${escapeHtml(item.code)}</option>`).join('')}`;
    const [status, config, hl7] = await Promise.all([api('/api/worklist/status'), api('/api/worklist/config'), api('/api/worklist/hl7')]);
    state.worklistConfig = config;
    const cards = [
      ['WORKLIST DICOM (MWL)', status.scp_worklist ? 'ONLINE' : 'OFFLINE', `AE ${status.router_ae_title} · porta ${status.port}`],
      ['MPPS', status.scp_mpps ? 'ONLINE' : 'OFFLINE', 'Andamento do exame'],
      ['RECEPTOR HL7', status.hl7.running ? 'ONLINE' : status.hl7.enabled ? 'ERROR' : 'OFFLINE', status.hl7.error || `MLLP porta ${status.hl7.port}`],
      ['WORKLIST DE ORIGEM', !status.upstream.enabled ? 'OFFLINE' : status.upstream.last_sync?.ok ? 'ONLINE' : status.upstream.last_sync ? 'ERROR' : 'WARNING', status.upstream.last_sync?.message || (status.upstream.enabled ? 'Aguardando a primeira sincronização' : 'Desligada')],
    ];
    $('#worklist-health').innerHTML = cards.map(([name, value, extra]) => `<article class="health-card ${/OFFLINE|ERROR/.test(value) ? 'error' : /WARNING/.test(value) ? 'warning' : ''}"><p>${name}</p><strong><span class="status-dot ${value === 'ONLINE' ? 'online' : ''}"></span> ${escapeHtml(value === 'OFFLINE' ? 'DESLIGADO' : statusLabel(value))}</strong><small>${escapeHtml(extra)}</small></article>`).join('');
    const counts = status.counts || {};
    $('#worklist-counts').innerHTML = [['AGENDADOS HOJE', counts.today], ['AGENDADOS (TOTAL)', counts.scheduled], ['EM ANDAMENTO', counts.in_progress], ['CONCLUÍDOS HOJE', counts.completed_today]].map(([name, value]) => `<article class="metric-card"><p>${name}</p><strong>${value ?? 0}</strong></article>`).join('');
    fillWorklistConfig(config);
    $('#hl7-table').innerHTML = hl7.length ? hl7.map(row => `<tr><td>${escapeHtml(formatUtc(row.created_at))}</td><td>${escapeHtml(row.source_ip)}</td><td>${escapeHtml(row.message_type || '—')}</td><td>${escapeHtml(row.control_id || '—')}</td><td>${badge(row.ack_code === 'AA' ? 'SUCCESS' : 'ERROR', row.ack_code)}</td><td>${escapeHtml(row.detail || '')}</td></tr>`).join('') : '<tr><td colspan="6" class="empty-cell">Nenhuma mensagem HL7 recebida.</td></tr>';
    await loadWorklistItems();
  }

  async function loadWorklistItems() {
    const form = $('#worklist-filter');
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(form)) if (value) params.set(key, value);
    const rows = await api(`/api/worklist?${params}`);
    state.worklist = rows;
    $('#worklist-table').innerHTML = rows.length ? rows.map(row => {
      const [cls, label] = WORKLIST_STATUS[row.status] || ['NEUTRAL', row.status];
      const actions = [row.source === 'MANUAL' ? `<button class="secondary" data-wl-edit="${row.id}">EDITAR</button>` : '', row.status === 'SCHEDULED' ? `<button class="secondary" data-wl-status="CANCELLED" data-wl-id="${row.id}">CANCELAR</button><button class="secondary" data-wl-status="COMPLETED" data-wl-id="${row.id}">CONCLUIR</button>` : `<button class="secondary" data-wl-status="SCHEDULED" data-wl-id="${row.id}">REAGENDAR</button>`].join('');
      return `<tr><td>${escapeHtml(formatDa(row.scheduled_date, row.scheduled_time))}</td><td>${escapeHtml(row.accession_number)}</td><td>${escapeHtml(formatPn(row.patient_name))}<br><small>${escapeHtml(row.patient_id)}</small></td><td>${escapeHtml(row.modality)}</td><td>${escapeHtml(row.station_ae_title || 'Qualquer')}</td><td>${escapeHtml(row.procedure_description || '—')}</td><td>${escapeHtml(WORKLIST_SOURCE[row.source] || row.source)}</td><td>${badge(cls, label)}</td><td><div class="action-group">${actions}</div></td></tr>`;
    }).join('') : '<tr><td colspan="9" class="empty-cell">Nenhum pedido para o filtro escolhido.</td></tr>';
  }

  function worklistFields(row = {}) {
    const value = field => (row[field] === null || row[field] === undefined ? '' : escapeHtml(row[field]));
    const date = row.scheduled_date ? `${row.scheduled_date.slice(0, 4)}-${row.scheduled_date.slice(4, 6)}-${row.scheduled_date.slice(6, 8)}` : new Date().toISOString().slice(0, 10);
    const time = row.scheduled_time ? `${row.scheduled_time.slice(0, 2)}:${row.scheduled_time.slice(2, 4) || '00'}` : '';
    const birth = row.patient_birth_date ? `${row.patient_birth_date.slice(0, 4)}-${row.patient_birth_date.slice(4, 6)}-${row.patient_birth_date.slice(6, 8)}` : '';
    const sex = ['', 'F', 'M', 'O'].map(code => `<option value="${code}" ${String(row.patient_sex || '') === code ? 'selected' : ''}>${{ '': '—', F: 'Feminino', M: 'Masculino', O: 'Outro' }[code]}</option>`).join('');
    return `<label>Accession number<input name="accession_number" value="${value('accession_number')}" maxlength="16" ${row.id ? 'readonly' : ''} required></label><label>Nome do paciente (SOBRENOME^NOME)<input name="patient_name" value="${value('patient_name')}" maxlength="64" required></label><label>ID do paciente (prontuário)<input name="patient_id" value="${value('patient_id')}" maxlength="64" required></label><label>Data de nascimento<input name="patient_birth_date" type="date" value="${birth}"></label><label>Sexo<select name="patient_sex">${sex}</select></label><label>Modalidade${modalitySelect(row.modality)}</label><label>AE da estação (vazio = qualquer equipamento da modalidade)<input name="station_ae_title" value="${value('station_ae_title')}" maxlength="16"></label><label>Data agendada<input name="scheduled_date" type="date" value="${date}" required></label><label>Hora<input name="scheduled_time" type="time" value="${time}"></label><label>Código do procedimento<input name="procedure_code" value="${value('procedure_code')}" maxlength="16"></label><label>Descrição do procedimento<input name="procedure_description" value="${value('procedure_description')}" maxlength="64"></label><label>Médico solicitante<input name="referring_physician" value="${value('referring_physician')}" maxlength="64"></label>`;
  }

  function fillWorklistConfig(config) {
    const form = $('#worklist-config');
    for (const input of form.elements) {
      if (!input.name || input.name.startsWith('map_')) continue;
      const current = config[input.name];
      if (input.type === 'checkbox') input.checked = Boolean(current);
      else if (input.name === 'hl7_allowed_sources') input.value = (current || []).join('\n');
      else input.value = current ?? '';
    }
    const mapping = config.hl7_mapping || {};
    $('#hl7-mapping').innerHTML = Object.entries(HL7_FIELDS).map(([key, label]) => `<label>${label}<input name="map_${key}" value="${escapeHtml(mapping[key] || '')}" placeholder="ex.: OBR-18" maxlength="12"></label>`).join('');
  }

  function worklistConfigPayload() {
    const form = $('#worklist-config');
    const payload = { hl7_mapping: {} };
    for (const input of form.elements) {
      if (!input.name) continue;
      if (input.name.startsWith('map_')) payload.hl7_mapping[input.name.slice(4)] = input.value.trim();
      else if (input.type === 'checkbox') payload[input.name] = input.checked;
      else if (input.type === 'number') payload[input.name] = Number(input.value);
      else if (input.name === 'hl7_allowed_sources') payload[input.name] = input.value.split(/[\s,;]+/).filter(Boolean);
      else payload[input.name] = input.value.trim();
    }
    return payload;
  }

  function showWorklistResult(result) {
    const box = $('#worklist-result');
    box.hidden = false;
    box.className = `queue-backlog ${result.ok ? '' : 'alert'}`;
    box.textContent = `${result.ok ? 'OK' : 'FALHOU'} · ${result.message}`;
  }

  async function onWorklistClick(event) {
    const data = event.target.dataset;
    try {
      if (data.wlEdit) {
        const row = state.worklist.find(item => String(item.id) === data.wlEdit);
        if (!row) return;
        openModal(`Editar pedido ${row.accession_number}`, worklistFields(row), async values => { await api(`/api/worklist/items/${row.id}`, { method: 'PUT', body: JSON.stringify(values) }); await loadWorklist(); });
      } else if (data.wlStatus) {
        const labels = { CANCELLED: 'Cancelar este pedido? Ele some da worklist das modalidades.', COMPLETED: 'Marcar como concluído? Ele some da worklist das modalidades.', SCHEDULED: 'Voltar este pedido para agendado? Ele reaparece na worklist das modalidades.' };
        if (!confirm(labels[data.wlStatus])) return;
        await api(`/api/worklist/items/${data.wlId}/status`, { method: 'POST', body: JSON.stringify({ status: data.wlStatus }) });
        await loadWorklist();
      }
    } catch (error) { alert(error.message); }
  }

  function openModal(title, fields, save) {
    const dialog = $('#modal');
    $('#modal-title').textContent = title;
    $('#modal-fields').innerHTML = fields;
    const form = $('#modal-form');
    form.onsubmit = async (event) => {
      event.preventDefault();
      const values = Object.fromEntries(new FormData(form));
      $$('#modal-fields input[type="checkbox"]').forEach(input => values[input.name] = input.checked);
      try { await save(values); dialog.close(); } catch (error) { alert(error.message); }
    };
    dialog.showModal();
  }

  function bindEvents() {
    $('#form-provision').addEventListener('submit', async (event) => {
      event.preventDefault();
      const password = $('#provision-password').value;
      if (password !== $('#provision-confirm').value) return showMessage('As senhas informadas não coincidem.');
      try {
        await api('/api/auth/provision', { method: 'POST', body: JSON.stringify({ username: $('#provision-username').value, password }) });
        showMessage('Administrador provisionado. Faça o primeiro login.', false);
        await verifyBootstrap();
        scrollToTop();
      } catch (error) { showMessage(error.message); }
    });
    $('#form-login').addEventListener('submit', async (event) => {
      event.preventDefault();
      try {
        await api('/api/auth/login', { method: 'POST', body: JSON.stringify({ username: $('#username').value, password: $('#password').value }) });
        const user = await api('/api/auth/me');
        if (user.must_change_password) {
          renderAuthScreen(true);
          $('#password-dialog').showModal();
        } else {
          renderApplication(user);
        }
      } catch (error) {
        renderAuthScreen(true);
        showMessage('Usuário ou senha inválidos.');
      }
    });
    $('#open-recovery').addEventListener('click', async () => {
      $('#login-message').textContent = '';
      $('#auth-form').hidden = true;
      $('#recovery-form').hidden = false;
      const status = await api('/api/auth/recovery').catch(() => ({ configured: false }));
      $('#recovery-unavailable').hidden = status.configured;
      $('#recovery-steps').hidden = !status.configured;
    });
    $('#close-recovery').addEventListener('click', () => renderAuthScreen(true));
    $('#form-recovery-request').addEventListener('submit', async (event) => {
      event.preventDefault();
      try {
        const result = await api('/api/auth/recovery/request', { method: 'POST', body: JSON.stringify({ username: $('#recovery-username').value }) });
        $('#recovery-request-code').value = result.request_code;
        $('#recovery-expires').textContent = result.expires_at;
        $('#recovery-mailto').href = result.mailto;
        $('#recovery-request-result').hidden = false;
        showMessage('Pedido gerado. Envie o e-mail; se o programa de e-mail não abrir, copie o pedido e envie para admin@voxelpacs.com.br.', false);
      } catch (error) { showMessage(error.message); }
    });
    $('#recovery-copy').addEventListener('click', () => navigator.clipboard.writeText($('#recovery-request-code').value).then(() => showMessage('Pedido copiado.', false)));
    $('#form-recovery-complete').addEventListener('submit', async (event) => {
      event.preventDefault();
      const password = $('#recovery-password').value;
      if (password !== $('#recovery-confirm').value) return showMessage('As senhas informadas não coincidem.');
      try {
        const result = await api('/api/auth/recovery/complete', { method: 'POST', body: JSON.stringify({ response_code: $('#recovery-response').value, new_password: password }) });
        event.target.reset();
        renderAuthScreen(true);
        $('#username').value = result.username;
        showMessage(result.message, false);
      } catch (error) { showMessage(error.message); }
    });
    $('#toggle-password').addEventListener('click', () => { const field = $('#password'); field.type = field.type === 'password' ? 'text' : 'password'; $('#toggle-password').textContent = field.type === 'password' ? 'Mostrar' : 'Ocultar'; });
    $('#force-password-form').addEventListener('submit', async (event) => {
      event.preventDefault(); const form = new FormData(event.target);
      try {
        await api('/api/auth/change-password', { method: 'POST', body: JSON.stringify(Object.fromEntries(form)) });
        $('#password-dialog').close();
        replacePath('/');
        renderAuthScreen(true);
        showMessage('Senha alterada. Entre novamente para continuar.', false);
      } catch (error) { $('#force-password-message').textContent = error.message; }
    });
    $$('.nav-item').forEach(button => button.addEventListener('click', () => visiblePage(button.dataset.page)));
    $('#refresh-dashboard').addEventListener('click', loadDashboard);
    $('#non-dicom-refresh').addEventListener('click', loadNonDicom);
    $('#non-dicom-test').addEventListener('click', () => api('/api/non-dicom/test', { method: 'POST' }).then(result => { alert(`Diretório: ${result.directory}\nVOXEL PACS: ${result.connection.status}`); loadNonDicom(); }).catch(error => alert(error.message)));
    $('#non-dicom-manual-test').addEventListener('click', () => { if (!confirm('Buscar um único teste manual já preparado? Esta ação não processa a fila nem inicia o processador.')) return; api('/api/non-dicom/manual-test', { method: 'POST', body: JSON.stringify({ confirmation: 'single-manual-test' }) }).then(result => { alert(result.detail || result.status); loadNonDicom(); }).catch(error => alert(error.message)); });
    $('#non-dicom-test-directory').addEventListener('click', () => api('/api/non-dicom/test', { method: 'POST' }).then(result => alert(`Diretório: ${result.directory}\n${result.root_path}`)).catch(error => alert(error.message)));
    $('#non-dicom-process').addEventListener('click', () => api('/api/non-dicom/process', { method: 'POST' }).then(loadNonDicom).catch(error => alert(error.message)));
    $('#non-dicom-retry-all').addEventListener('click', () => { if (confirm('Reprocessar todas as tarefas Non-DICOM que falharam?')) api('/api/non-dicom/retry-all', { method: 'POST' }).then(loadNonDicom).catch(error => alert(error.message)); });
    $('#non-dicom-queue-table').addEventListener('click', event => { const target = event.target; const submissionId = target.dataset.nonDicomRetry; if (submissionId) api(`/api/non-dicom/retry/${submissionId}`, { method: 'POST' }).then(loadNonDicom).catch(error => alert(error.message)); if (target.dataset.nonDicomXml) api(`/api/non-dicom/${target.dataset.nonDicomXml}/xml`).then(xml => alert(xml)).catch(error => alert(error.message)); if (target.dataset.nonDicomFolder) api(`/api/non-dicom/${target.dataset.nonDicomFolder}/open-folder`, { method: 'POST' }).catch(error => alert(error.message)); });
    $('#non-dicom-config').addEventListener('submit', event => { event.preventDefault(); const form = new FormData(event.target); const token = String(form.get('voxel_pacs_token') || ''); const values = Object.fromEntries(form); delete values.voxel_pacs_token; ['polling_interval_seconds', 'max_attempts', 'max_file_size_mb', 'timeout_seconds'].forEach(key => values[key] = Number(values[key])); values.delete_file_after_success = form.get('delete_file_after_success') === 'on'; api('/api/non-dicom/config', { method: 'POST', body: JSON.stringify({ values, ...(token ? { voxel_pacs_token: token } : {}) }) }).then(() => { event.target.elements.voxel_pacs_token.value = ''; alert('Configuração Non-DICOM salva.'); loadNonDicom(); }).catch(error => alert(error.message)); });
    $$('.refresh-table').forEach(button => button.addEventListener('click', () => ({studies:loadStudies,queue:loadQueue,logs:loadLogs,audit:loadLogs}[button.dataset.resource])()));
    $('#start-scp').addEventListener('click', () => api('/api/dicom/start', { method: 'POST' }).then(loadDicom).catch(error => alert(error.message)));
    $('#stop-scp').addEventListener('click', () => api('/api/dicom/stop', { method: 'POST' }).then(loadDicom).catch(error => alert(error.message)));
    $('#copy-dicom').addEventListener('click', async () => { await navigator.clipboard.writeText($('#dicom-copy').textContent); $('#copy-dicom').textContent = 'COPIADO'; setTimeout(() => $('#copy-dicom').textContent = 'COPIAR CONFIGURAÇÃO', 1200); });
    $('#queue-table').addEventListener('click', event => {
      const data = event.target.dataset;
      if (data.queueDetails) { showQueueDetails(data.queueDetails).catch(error => alert(error.message)); return; }
      if (data.queueVerify) { event.target.disabled = true; event.target.textContent = 'CONSULTANDO…'; api(`/api/queue/${data.queueVerify}/verify`, { method: 'POST' }).then(loadQueue).catch(error => { alert(error.message); loadQueue(); }); return; }
      if (!data.queueAction) return;
      api(`/api/queue/${data.id}/${data.queueAction}`, { method: 'POST' }).then(loadQueue).catch(error => alert(error.message));
    });
    $('#queue-search').addEventListener('submit', event => { event.preventDefault(); loadQueue().catch(error => alert(error.message)); });
    $('#modalities-table').addEventListener('click', onModalitiesClick);
    $('#attempts-table').addEventListener('click', onModalitiesClick);
    $('#destinations-table').addEventListener('click', onDestinationsClick);
    $('#outbound-ae-form').addEventListener('submit', event => { event.preventDefault(); const value = new FormData(event.target).get('outbound_ae_title'); api('/api/settings/dicom', { method: 'PATCH', body: JSON.stringify({ values: { outbound_ae_title: value } }) }).then(() => { alert('AE de saída salvo. Destinos DICOM foram pausados se o valor mudou: teste o C-ECHO de novo.'); loadDicom(); }).catch(error => alert(error.message)); });
    $('#learning-enable').addEventListener('click', () => api('/api/dicom/learning', { method: 'POST', body: JSON.stringify({ hours: Number($('#learning-hours').value) }) }).then(loadModalities).catch(error => alert(error.message)));
    $('#learning-disable').addEventListener('click', () => api('/api/dicom/learning', { method: 'DELETE' }).then(loadModalities).catch(error => alert(error.message)));
    $('#add-worklist').addEventListener('click', async () => { await ensureModalityCodes().catch(() => null); openModal('Novo pedido de exame', worklistFields(), async values => { await api('/api/worklist/items', { method: 'POST', body: JSON.stringify(values) }); await loadWorklist(); }); });
    $('#worklist-filter').addEventListener('submit', async (event) => { event.preventDefault(); try { await loadWorklistItems(); } catch (error) { alert(error.message); } });
    $('#worklist-table').addEventListener('click', onWorklistClick);
    $('#worklist-config').addEventListener('submit', async (event) => { event.preventDefault(); try { await api('/api/worklist/config', { method: 'PUT', body: JSON.stringify(worklistConfigPayload()) }); showWorklistResult({ ok: true, message: 'Configuração da worklist salva.' }); await loadWorklist(); } catch (error) { showWorklistResult({ ok: false, message: error.message }); } });
    $('#worklist-echo').addEventListener('click', async () => { try { showWorklistResult(await api('/api/worklist/upstream/echo', { method: 'POST' })); } catch (error) { showWorklistResult({ ok: false, message: error.message }); } });
    $('#worklist-sync').addEventListener('click', async () => { try { showWorklistResult(await api('/api/worklist/sync', { method: 'POST' })); await loadWorklist(); } catch (error) { showWorklistResult({ ok: false, message: error.message }); } });
    $('#add-modality').addEventListener('click', async () => { await ensureModalityCodes().catch(() => null); openModal('Adicionar modalidade', modalityFields(), async values => { values.port = Number(values.port); await api('/api/modalities', { method: 'POST', body: JSON.stringify(values) }); await loadModalities(); }); });
    $('#add-destination').addEventListener('click', () => openModal('Adicionar destino DICOM', '<label>Nome<input name="name" required></label><label>AE Title do destino<input name="ae_title" maxlength="16" required></label><label>IP / Host<input name="host" required></label><label>Porta<input name="port" type="number" value="104" min="1" max="65535" required></label><label>Prioridade<select name="priority"><option value="1">CRÍTICA</option><option value="2">ALTA</option><option value="3" selected>NORMAL</option><option value="4">BAIXA</option></select></label><label class="checkbox-label"><input name="tls_enabled" type="checkbox"> TLS habilitado</label><p class="helper">Só destinos DICOM (C-STORE) são suportados. O destino será criado PAUSADO; depois, use TESTAR C-ECHO e HABILITAR.</p>', async values => { values.kind = 'DICOM'; values.tls_enabled = values.tls_enabled === 'on'; values.port = Number(values.port); values.priority = Number(values.priority); await api('/api/destinations', { method: 'POST', body: JSON.stringify(values) }); await loadDestinations(); }));
    $('#settings-system').addEventListener('submit', event => { event.preventDefault(); const form = new FormData(event.target); api('/api/settings/system', { method: 'PATCH', body: JSON.stringify({ values: Object.fromEntries(form) }) }).then(() => alert('Configurações salvas.')).catch(error => alert(error.message)); });
    bindVpn();
    $('#settings-commitment').addEventListener('submit', event => { event.preventDefault(); const form = event.target; api('/api/settings/dicom', { method: 'PATCH', body: JSON.stringify({ values: { storage_commitment_enabled: form.elements.storage_commitment_enabled.checked, storage_commitment_reply: form.elements.storage_commitment_reply.value } }) }).then(() => { alert('Confirmação de armazenamento salva.'); loadDiagnostics(); }).catch(error => alert(error.message)); });
    $('#diagnostic-local-echo').addEventListener('click', () => runDiagnostic('C-ECHO local do Router', () => api('/api/diagnostics/local-echo', { method: 'POST' })));
    $('#diagnostic-modality-echo').addEventListener('click', () => { const id = $('#diagnostic-modality').value; if (id) runDiagnostic('C-ECHO Router → modalidade', () => api(`/api/diagnostics/modalities/${id}/echo`, { method: 'POST' })); });
    $('#diagnostic-modality-commitment').addEventListener('click', () => { const id = $('#diagnostic-modality').value; if (id) runDiagnostic('Confirmação de armazenamento em nova associação', () => api(`/api/diagnostics/modalities/${id}/commitment`, { method: 'POST' })).then(loadDiagnostics); });
    $('#diagnostic-destination-echo').addEventListener('click', () => { const id = $('#diagnostic-destination').value; if (id) runDiagnostic('C-ECHO do destino', () => api(`/api/destinations/${id}/echo`, { method: 'POST' })); });
    $('#diagnostic-refresh').addEventListener('click', () => loadDiagnostics().catch(error => alert(error.message)));
    $('#settings-storage').addEventListener('submit', event => { event.preventDefault(); const form = new FormData(event.target); api('/api/settings/storage', { method: 'PATCH', body: JSON.stringify({ values: { retention_hours: Number(form.get('retention_hours')), auto_delete: form.get('auto_delete') === 'on' } }) }).then(() => alert('Política de retenção salva.')).catch(error => alert(error.message)); });
    $('#change-username').addEventListener('submit', event => { event.preventDefault(); api('/api/auth/username', { method: 'PUT', body: JSON.stringify(Object.fromEntries(new FormData(event.target))) }).then(() => alert('Usuário alterado.')).catch(error => alert(error.message)); });
    $('#change-password').addEventListener('submit', event => { event.preventDefault(); api('/api/auth/change-password', { method: 'POST', body: JSON.stringify(Object.fromEntries(new FormData(event.target))) }).then(() => { alert('Senha alterada; entre novamente.'); location.reload(); }).catch(error => alert(error.message)); });
    $('#logout').addEventListener('click', async () => {
      renderAuthChecking();
      try { await api('/api/auth/logout', { method: 'POST' }); }
      finally {
        replacePath('/');
        await verifyBootstrap();
      }
    });
  }

  bindEvents(); initialize();
  pollServiceState(); window.setInterval(pollServiceState, 20000);
})();
