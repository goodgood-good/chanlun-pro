(function () {
  'use strict';
  // 嵌入式的图表和设置可以在没有第二个导航栏的情况下保持完整的显示效果。
  document.documentElement.classList.toggle('cp-embedded', window.self !== window.top);
  function syncTheme() {
    try {
      const theme = JSON.parse(localStorage.getItem(window.WorkspaceDevice?.preferenceKey('tv_chart') || 'tv_chart') || '{}').theme;
      if (theme === 'light' || theme === 'dark') {
        document.documentElement.classList.toggle('cl-theme-dark', theme === 'dark');
      }
    } catch (_) { /* 存储功能是可选的。 */ }
  }
  syncTheme();
  window.addEventListener('storage', function (event) {
    if (event.key === (window.WorkspaceDevice?.preferenceKey('tv_chart') || 'tv_chart')) syncTheme();
  });
  window.addEventListener('workspace-preferences-ready', syncTheme);
})();
