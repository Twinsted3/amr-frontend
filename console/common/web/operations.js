(() => {
  const headingActions = document.querySelector('[data-heading-actions]');
  if (headingActions) document.getElementById('page-heading-actions').append(headingActions);

  const clock = document.getElementById('console-clock');
  const timeFormat = new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  });
  function updateClock() {
    const now = new Date();
    clock.dateTime = now.toISOString();
    clock.textContent = timeFormat.format(now).replaceAll('/', '-');
  }
  updateClock();
  setInterval(updateClock, 1000);

  const button = document.getElementById('nav-toggle');
  const narrow = matchMedia('(max-width: 700px)');
  let preference;
  try {
    preference = sessionStorage.getItem('amr-navigation');
  } catch {
    // Navigation still works if browser storage is unavailable.
  }
  function setNavigation(collapsed) {
    document.body.dataset.navCollapsed = String(collapsed);
    button.setAttribute('aria-expanded', String(!collapsed));
    button.setAttribute('aria-label', collapsed ? '展开导航' : '折叠导航');
    button.title = button.getAttribute('aria-label');
  }
  function viewportNavigation() {
    setNavigation(narrow.matches || preference === 'collapsed');
  }
  viewportNavigation();
  narrow.addEventListener('change', viewportNavigation);
  button.addEventListener('click', () => {
    const collapsed = button.getAttribute('aria-expanded') === 'true';
    setNavigation(collapsed);
    if (!narrow.matches) {
      preference = collapsed ? 'collapsed' : 'expanded';
      try {
        sessionStorage.setItem('amr-navigation', preference);
      } catch {
        // The current page can still change the navigation width.
      }
    }
  });

  const badge = document.getElementById('ros-connection');
  const runtime = document.body.dataset.runtime;
  let checking = false;
  async function readState(path) {
    const response = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(2200)});
    if (!response.ok) throw new Error('Status unavailable');
    return response.json();
  }
  async function showRosStatus() {
    if (checking || document.hidden) return;
    if (runtime === '轻量仿真' || runtime === '仿真回放') {
      badge.textContent = runtime === '轻量仿真' ? 'ROS 无需连接' : 'ROS · 回放';
      return;
    }
    checking = true;
    try {
      if (runtime.startsWith('RoboKit')) {
        const state = await readState('/api/field/state');
        const connected = ['robokit-pair','rk'].includes(state.profile) ?
          Object.values(state.vehicles).every(car => car.online) : state.vehicle?.online === true;
        badge.textContent = connected ? 'TCP 已连接' : 'TCP 待核对';
        badge.classList.toggle('teal', connected);
      } else if (document.body.dataset.mode === 'sim') {
        const fleet = await readState('/api/fleet/state');
        const profiles = typeof snapshot === 'undefined' ? [] : (snapshot?.vehicles || []);
        const connected = fleet.connected === true || profiles.some(item =>
          item.telemetry?.mode === 'ros2' && item.telemetry.online === true);
        badge.textContent = connected ? 'ROS 已连接' : 'ROS 未连接';
        badge.classList.toggle('teal', connected);
      } else {
        const profiles = typeof snapshot === 'undefined' ? [] : (snapshot?.vehicles || []);
        const viaGateway = profiles.some(item => item.telemetry?.mode === 'ros2' && item.telemetry.online === true);
        const control = viaGateway ? null : await readState('/api/field/state');
        const connected = viaGateway || control?.vehicle?.online === true;
        const known = Boolean(control?.vehicle || profiles.some(item => item.source === 'ros2'));
        badge.textContent = connected ? 'ROS 已连接' : known ? 'ROS 未连接' : 'ROS 未接入';
        badge.classList.toggle('teal', connected);
      }
    } catch {
      badge.textContent = runtime.startsWith('RoboKit') ? 'TCP 状态不可读' : 'ROS 状态不可读';
      badge.classList.remove('teal');
    } finally {
      checking = false;
    }
  }
  showRosStatus();
  setInterval(showRosStatus, 2500);
  document.addEventListener('visibilitychange', showRosStatus);
})();
