(() => {
  'use strict';
  const profile = document.querySelector('.machine-profile');
  if (!profile) return;
  const name = document.querySelector('#profile-title');
  const id = profile.querySelector('.machine-id');
  const description = profile.querySelector('.machine-description');
  const avatar = profile.querySelector('.machine-avatar');
  const fallback = profile.querySelector('.avatar-fallback');
  const defaultAvatar = avatar.getAttribute('src');
  const favicon = document.querySelector('link[rel="icon"]');
  const defaultFavicon = favicon?.getAttribute('href');
  const defaultFaviconType = favicon?.getAttribute('type');
  const footerTitle = document.querySelector('.site-footer span');
  const status = profile.querySelector('.profile-status');
  const retry = document.querySelector('#retry-profile');

  const config = window.HOMEPAGE_CONFIG || {};

  const text = (value) => typeof value === 'string' ? value.trim() : '';
  function safeUrl(value) {
    try {
      const url = new URL(text(value));
      return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url.href : '';
    } catch { return ''; }
  }
  function avatarFallback() {
    if (favicon && defaultFavicon) {
      favicon.setAttribute('href', defaultFavicon);
      if (defaultFaviconType) favicon.setAttribute('type', defaultFaviconType);
    }
    avatar.hidden = true;
    fallback.hidden = false;
  }
  avatar.addEventListener('error', avatarFallback);
  avatar.addEventListener('load', () => { avatar.hidden = false; fallback.hidden = true; });
  if (avatar.complete && !avatar.naturalWidth) avatarFallback();

  function render(data) {
    const instance = text(data.instanceIdentify);
    const friendlyName = text(data.friendlyName) || instance;
    const bio = text(data.description) || '网站、工具与创作，从这里开始探索。';
    name.textContent = friendlyName;
    const websiteAddress = safeUrl(data.websiteUrl);
    id.textContent = websiteAddress
      ? new URL(websiteAddress).hostname
      : (window.location.hostname || instance);
    description.textContent = bio;
    description.hidden = !bio;
    const icon = safeUrl(data.iconUrl);
    if (favicon && defaultFavicon) {
      favicon.setAttribute('href', icon || defaultFavicon);
      if (icon) favicon.removeAttribute('type');
      else if (defaultFaviconType) favicon.setAttribute('type', defaultFaviconType);
    }
    const source = icon || defaultAvatar;
    if (avatar.getAttribute('src') !== source) avatar.src = source;
    avatar.hidden = false;
    fallback.hidden = true;
    document.title = `${friendlyName} · 公开作品集`;
    if (footerTitle) footerTitle.textContent = document.title;
    for (const selector of ['meta[property="og:title"]', 'meta[name="twitter:title"]']) {
      document.querySelector(selector)?.setAttribute('content', document.title);
    }
    for (const selector of ['meta[name="description"]', 'meta[property="og:description"]', 'meta[name="twitter:description"]']) {
      document.querySelector(selector)?.setAttribute('content', bio);
    }
    profile.dataset.state = 'ready';
  }

  async function waitForProfileAssets() {
    let timeout;
    const avatarReady = avatar.hidden || !avatar.getAttribute('src')
      ? Promise.resolve()
      : avatar.decode().catch(avatarFallback);
    try {
      await Promise.race([
        Promise.all([avatarReady, document.fonts?.ready]),
        new Promise((resolve) => { timeout = setTimeout(resolve, 2500); }),
      ]);
      // If the image is still pending, reveal a stable icon, not a partial image.
      if (!avatar.complete || !avatar.naturalWidth) avatarFallback();
    } finally {
      clearTimeout(timeout);
    }
  }

  async function loadProfile() {
    profile.setAttribute('aria-busy', 'true');
    retry.disabled = true;
    status.hidden = true;
    try {
      const response = await fetch(config.profileEndpoint || '/api/instance-publicinfo', {
        method: 'GET', cache: 'no-store', credentials: 'omit',
        headers: { Accept: 'application/json' }, signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) throw new Error('unavailable');
      const body = await response.json();
      const expectedInstance = text(config.expectedInstance) || text(profile.dataset.instance);
      if (body.typeCode !== 1 || !text(body.content?.instanceIdentify)
        || (expectedInstance && body.content.instanceIdentify !== expectedInstance)) throw new Error('invalid response');
      render(body.content);
      await waitForProfileAssets();
    } catch {
      profile.dataset.state = 'error';
      status.hidden = false;
    } finally {
      profile.setAttribute('aria-busy', 'false');
      retry.disabled = false;
      window.revealHomepage?.();
    }
  }
  retry.addEventListener('click', loadProfile);
  loadProfile();
})();
