(() => {
  const root = document.getElementById('portfolio');
  if (!root) return;
  const en = document.documentElement.lang === 'en';
  const t = (tr, english) => en ? english : tr;
  const presets = ['Microblading', 'Powder Brows', 'Hybrid Brows', 'Hybrid Remover',
    'Brow Henna', 'Kaş Tasarımı', 'Kaş Laminasyonu', 'Kaş Vitamini', 'Lash Lifting', 'Lip Blush'];
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    node.className = cls;
    if (text) node.textContent = text;
    return node;
  };
  function button(text, action, cls = '') {
    const b = el('button', cls, text);
    b.type = 'button';
    b.onclick = action;
    return b;
  }
  let state, busy = false, dirty = false;
  const status = el('p', 'pf-note');
  status.role = 'status';
  const strip = el('div', 'pf-strip');
  const chips = el('div', 'pf-chips');
  const actions = el('div', 'pf-actions');
  const count = el('span', 'pf-count');
  const heading = el('div', 'pf-row');
  const services = el('h4', '', t('Yaptığım işlemler', 'My services'));
  const modal = el('dialog', 'pf pf-dialog');
  modal.setAttribute('aria-label', t('Portföyüm', 'Portfolio'));
  const mediaFor = id => state.library.find(item => item.id === id);
  const warn = text => showToast(text, { type: 'error' });
  const changed = () => {
    dirty = true;
    status.textContent = t('Kaydedilmemiş değişiklikler', 'Unsaved changes');
  };
  function media(item, preview = false) {
    const video = item.kind === 'video';
    const node = el(video ? 'video' : 'img', '');
    if (video) {
      node.controls = preview;
      node.playsInline = true;
      node.preload = 'metadata';
      node.muted = !preview;
    } else {
      node.loading = 'lazy';
      node.alt = t('İşlem fotoğrafı', 'Procedure photo');
    }
    node.src = item.url + (video ? '#t=0.1' : '');
    return node;
  }
  function dialog(title) {
    const row = el('div', 'pf-row');
    row.append(el('h4', '', title), button(t('Kapat', 'Close'), () => modal.close()));
    modal.replaceChildren(row);
    modal.onclose = () => modal.replaceChildren();
    modal.showModal();
  }
  function preview(index) {
    dialog(t('Önizleme', 'Preview'));
    const stage = el('div', 'pf-stage');
    const label = el('strong', '');
    function move(delta) {
      index = (index + delta + state.media.length) % state.media.length;
      stage.replaceChildren(media(mediaFor(state.media[index]), true));
      label.textContent = (index + 1) + ' / ' + state.media.length;
    }
    const controls = el('div', 'pf-row');
    controls.append(button(t('← Önceki', '← Previous'), () => move(-1)), label,
      button(t('Sonraki →', 'Next →'), () => move(1)));
    modal.append(stage, controls);
    move(0);
  }
  function renderStrip() {
    strip.replaceChildren();
    count.replaceChildren();
    if (state.media.length) count.append(button(t('Düzenle', 'Edit'), choose));
    count.append(document.createTextNode(state.media.length + ' / 24'));
    state.media.forEach((id, i) => {
      const item = mediaFor(id);
      const card = el('div', 'pf-card');
      const tile = button('', () => preview(i), 'pf-tile');
      tile.append(media(item), el('span', '', (item.kind === 'video' ? '▶ ' : '') +
        (i ? String(i + 1) : t('Kapak', 'Cover'))));
      const tools = el('div', 'pf-tools');
      if (i) tools.append(button(t('Kapak yap', 'Set cover'), () => {
        state.media.splice(i, 1);
        state.media.unshift(id);
        changed(); renderStrip(); strip.scrollLeft = 0;
      }));
      const remove = button('×', () => {
        state.media.splice(i, 1);
        changed(); renderStrip();
      });
      remove.id = 'pf-remove-' + id;
      remove.setAttribute('aria-label', t('Portföyden çıkar ', 'Remove from portfolio ') + (i + 1));
      tools.append(remove);
      card.append(tile, tools);
      strip.append(card);
    });
    const add = button(t('＋ Medya seç', '＋ Choose media'), choose, 'pf-add');
    if (!state.media.length && state.library.length) {
      const stack = el('span', 'pf-stack');
      stack.setAttribute('aria-hidden', 'true');
      state.library.slice(0, 3).forEach(item => stack.append(media(item)));
      add.prepend(stack);
    }
    strip.append(add);
  }
  function choose() {
    dialog(t('Çalışmalarım', 'My work'));
    let selected = [...state.media];
    const grid = el('div', 'pf-grid');
    const done = button('', () => {
      if (selected.join() !== state.media.join()) changed();
      state.media = selected;
      renderStrip(); modal.close();
    }, 'pf-primary');
    const note = el('p', '');
    note.role = 'status';
    const upload = el('input', '');
    upload.type = 'file'; upload.hidden = true; upload.accept = 'video/mp4';
    const clip = button(t('＋ Video ekle', '＋ Add video'), () => upload.click());
    const refresh = () => {
      done.textContent = t('Seçimi uygula', 'Apply selection') + ' · ' + selected.length + '/24';
      for (const tile of grid.children) {
        const i = selected.indexOf(tile.dataset.id);
        tile.setAttribute('aria-pressed', String(i >= 0));
        tile.lastChild.textContent = (tile.dataset.video ? '▶ ' : '') + (i < 0 ? '+' : i + 1);
      }
    };
    function addTile(item, first = false) {
      const tile = button('', () => {
        const i = selected.indexOf(item.id);
        if (i >= 0) selected.splice(i, 1);
        else if (selected.length < 24) selected.push(item.id);
        else { note.textContent = t('En fazla 24 seçim.', 'Choose up to 24.'); return; }
        note.textContent = ''; refresh();
      }, 'pf-tile');
      // The portal's double-tap guard distinguishes buttons by DOM id.
      tile.id = 'pf-pick-' + item.id;
      tile.dataset.id = item.id;
      if (item.kind === 'video') tile.dataset.video = '1';
      tile.append(media(item), el('span', ''));
      if (first) grid.prepend(tile); else grid.append(tile);
    }
    state.library.forEach(item => addTile(item));
    upload.onchange = async () => {
      const file = upload.files[0];
      if (!file) return;
      upload.value = '';
      if (file.size > 25 * 1024 * 1024) { note.textContent = 'MP4 · 25 MB max'; return; }
      const data = new FormData();
      data.append('clip', file);
      clip.disabled = true;
      note.textContent = t('Yükleniyor…', 'Uploading…');
      try {
        const item = await fetchJSON('/api/portfolio/clips', { method: 'POST', body: data });
        state.library.unshift(item);
        addTile(item, true);
        if (selected.length < 24) selected.push(item.id);
        refresh(); note.textContent = t('Video eklendi.', 'Video added.');
      } catch (err) { note.textContent = err.message; }
      finally { clip.disabled = false; }
    };
    const row = el('div', 'pf-row');
    row.append(clip, el('small', '', 'MP4 · 25 MB max'), upload);
    modal.append(el('p', '', t('Fotoğraflarım bölümündeki görselleri istediğin sırayla seç. İlk seçim kapağın olur.',
      'Tap photos from My Photos in display order. The first becomes your cover.')), row, note, grid, done);
    refresh();
  }
  function renderChips() {
    chips.replaceChildren();
    const all = [...new Set([...presets, ...state.custom_services, ...state.services])];
    for (const label of all) {
      const chip = button(label, () => {
        const i = state.services.indexOf(label);
        if (i < 0) state.services.push(label); else state.services.splice(i, 1);
        chip.setAttribute('aria-pressed', String(i < 0));
        changed();
      });
      chip.setAttribute('aria-pressed', String(state.services.includes(label)));
      chips.append(chip);
    }
    const add = button(t('＋ İşlem ekle', '＋ Add service'), () => {
      const pill = el('form', 'pf-pill');
      const field = el('input', '');
      field.maxLength = 45; field.required = true;
      field.placeholder = t('İşlem adı', 'Service name');
      field.setAttribute('aria-label', field.placeholder);
      const ok = el('button', '', '✓');
      ok.setAttribute('aria-label', t('Ekle', 'Add'));
      const cancel = () => { pill.replaceWith(add); add.focus(); };
      const close = button('×', cancel);
      close.setAttribute('aria-label', t('İptal', 'Cancel'));
      field.onkeydown = e => { if (e.key === 'Escape') cancel(); };
      pill.onsubmit = e => {
        e.preventDefault();
        const value = field.value.trim().replace(/\s+/g, ' ');
        if (!value) return;
        const match = all.find(s => s.localeCompare(value, 'tr', { sensitivity: 'base' }) === 0);
        if (!match && state.custom_services.length >= 20) return warn(t('En fazla 20 özel işlem.', 'Up to 20 custom services.'));
        if (!match) state.custom_services.push(value);
        if (!state.services.includes(match || value)) state.services.push(match || value);
        changed(); renderChips();
      };
      pill.append(field, ok, close); add.replaceWith(pill); field.focus();
    }, 'pf-new');
    chips.append(add);
  }
  async function save(published) {
    if (busy) return;
    if (published && !state.published && !confirm(t(
      'Adın, profil görselin, uzmanlık durumun, seçtiğin işlemler ve izinli çalışmaların herkese açık olacak. Yayınlansın mı?',
      'Publish your name, portrait, expert status, selected services and work you have permission to share?'))) return;
    busy = true; root.inert = true;
    status.textContent = t('Kaydediliyor…', 'Saving…');
    try {
      const {media, services, custom_services} = state;
      const withdrawing = state.published && !published;
      const result = await fetchJSON('/api/portfolio', {method:'PUT', headers:{'Content-Type':'application/json'},
        body: JSON.stringify(withdrawing ? {published:false} : {media, services, custom_services, published})});
      Object.assign(state, result);
      const pending = withdrawing && dirty;
      dirty = false; renderActions();
      if (pending) changed();
    } catch (err) { status.textContent = t('Kaydedilemedi. Tekrar dene.', 'Save failed. Please retry.'); }
    finally { busy = false; root.inert = false; }
  }
  function renderActions() {
    actions.replaceChildren();
    status.textContent = state.published ? t('Yayında', 'Published') : t('Taslak · Yalnızca sen görebilirsin', 'Private draft');
    if (state.published) {
      const link = el('a', '', t('Profilimi aç ↗', 'View profile ↗'));
      link.href = 'https://www.shiningbrowsacademy.com/experts/' + state.slug;
      link.target = '_blank'; link.rel = 'noopener';
      actions.append(link, button(t('Bağlantıyı kopyala', 'Copy link'), async () => {
        try { await navigator.clipboard.writeText(link.href); showToast(t('Kopyalandı', 'Copied')); }
        catch { status.textContent = link.href; }
      }), button(t('Yayından kaldır', 'Unpublish'), () => save(false)));
    } else actions.append(button(t('Taslağı kaydet', 'Save draft'), () => save(false)));
    actions.append(button(state.published ? t('Değişiklikleri yayınla', 'Publish changes') :
      t('Web’de yayınla', 'Publish online'), () => save(true), 'pf-primary'));
  }
  function syncPhotos(photos) {
    if (!state || !Array.isArray(photos)) return;
    state.library = [...photos.map(p => ({id:'p:' + p.id, url:p.image_url, kind:'image'})),
      ...state.library.filter(item => item.kind === 'video')];
    state.media = state.media.filter(mediaFor);
    renderStrip();
  }
  async function open() {
    if (state) return;
    root.hidden = false;
    root.textContent = t('Portföy yükleniyor…', 'Loading portfolio…');
    try {
      state = await fetchJSON('/api/portfolio');
      heading.replaceChildren(el('h3', '', t('Portföyüm', 'My portfolio')), count);
      root.replaceChildren(heading, el('p', '', t('Çalışmalarını seç. Portföyden çıkardığın görseller Fotoğraflarım’da kalır.',
        'Choose your work. Removing a photo here keeps it in My Photos.')), strip, services, chips, status, actions, modal);
      renderStrip(); renderChips(); renderActions();
    } catch {
      state = null;
      root.replaceChildren(el('p', '', t('Portföy yüklenemedi.', 'Portfolio unavailable.')), button(t('Tekrar dene', 'Retry'), open));
    }
  }
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
  window.portfolioEditor = {open, syncPhotos};
})();
