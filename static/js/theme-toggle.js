/* One-click Dark / Light switch. Remembers the choice (localStorage).
   Loaded in <head> so the saved theme is applied before the page paints
   (no flash). Tiny, no dependencies. */
(function () {
  var KEY = 'aiaps-theme', root = document.documentElement;
  function get() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function set(v) { try { localStorage.setItem(KEY, v); } catch (e) {} }
  var saved = get();
  var theme = (saved === 'light' || saved === 'dark') ? saved : 'dark';
  root.setAttribute('data-theme', theme);
  root.setAttribute('data-bs-theme', theme);

  var SUN = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
  var MOON = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';

  function apply(t, btn) {
    root.setAttribute('data-theme', t);
    root.setAttribute('data-bs-theme', t);
    if (btn) {
      btn.innerHTML = t === 'dark' ? SUN : MOON;          /* show what you will switch TO */
      var label = t === 'dark' ? 'Switch to light mode' : 'Switch to dark mode';
      btn.title = label; btn.setAttribute('aria-label', label);
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    var btn = document.createElement('button');
    btn.type = 'button'; btn.id = 'themeToggle'; btn.className = 'theme-toggle';
    apply(theme, btn);
    btn.addEventListener('click', function () {
      theme = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      set(theme); apply(theme, btn);
    });
    /* Put it in the navbar (right side, just before the user menu); pages
       without a navbar (login, setup...) get a small floating button top-right. */
    var navs = document.querySelectorAll('.navbar .navbar-nav');
    var host = navs.length ? navs[navs.length - 1] : null;
    if (host) {
      var li = document.createElement('li');
      li.className = 'nav-item d-flex align-items-center theme-toggle-item';
      btn.className = 'theme-toggle theme-toggle--nav';
      li.appendChild(btn);
      host.insertBefore(li, host.firstChild);
    } else if (document.querySelector('.kiosk-topbar-right')) {
      /* kiosk home page: sit inside the top bar, after the Login button */
      btn.className = 'theme-toggle theme-toggle--nav';
      document.querySelector('.kiosk-topbar-right').appendChild(btn);
    } else {
      btn.className = 'theme-toggle theme-toggle--float';
      document.body.appendChild(btn);
    }
  });
})();
