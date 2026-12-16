(() => {
  const root = document.getElementById('portfolio');
  if (!root) return;
  const en = document.documentElement.lang === 'en';
  const t = (tr, english) => en ? english : tr;
  const presets = ['Microblading', 'Powder Brows', 'Hybrid Brows', 'Hybrid Remover',
    'Brow Henna', 'Kaş Tasarımı', 'Kaş Laminasyonu', 'Kaş Vitamini', 'Lash Lifting', 'Lip Blush'];
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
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
  const igHeading = el('h4', '', 'Instagram');
  const igWrap = el('label', 'pf-ig');
  const igPrefix = el('span', 'pf-ig-prefix', '@');
  const igInput = el('input', '');
  igInput.type = 'text';
  igInput.maxLength = 60;
  igInput.autocomplete = 'off';
  igInput.spellcheck = false;
  igInput.setAttribute('autocapitalize', 'none');
  igInput.placeholder = t('kullaniciadi', 'username');
  igInput.setAttribute('aria-label', t('Instagram kullanıcı adı', 'Instagram username'));
  igInput.oninput = () => {
    if (!state) return;
    state.instagram = igInput.value;
    changed();
  };
  igWrap.append(igPrefix, igInput);
  const modal = el('dialog', 'pf pf-dialog');
  modal.setAttribute('aria-label', t('Portföyüm', 'Portfolio'));
  const mediaFor = id => state.library.find(item => item.id === id);
  const warn = text => showToast(text, { type: 'error' });
  const changed = () => {
    dirty = true;
    status.textContent = t('Kaydedilmemiş değişiklikler', 'Unsaved changes');
  };
  function photoEl(item) {
    const img = el('img', '');
    img.loading = 'lazy';
    img.alt = t('İşlem fotoğrafı', 'Procedure photo');
    img.src = item.url;
    return img;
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
      stage.replaceChildren(photoEl(mediaFor(state.media[index])));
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
    count.textContent = state.media.length + ' / 24';
    state.media.forEach((id, i) => {
      const item = mediaFor(id);
      if (!item) return;
      const card = el('div', 'pf-card');
      const tile = button('', () => preview(i), 'pf-tile');
      tile.append(photoEl(item), el('span', '', i ? String(i + 1) : t('Kapak', 'Cover')));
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
    const add = button(t('＋ Fotoğraf seç', '＋ Choose photos'), choose, 'pf-add');
    if (!state.media.length && state.library.length) {
      const stack = el('span', 'pf-stack');
      stack.setAttribute('aria-hidden', 'true');
      state.library.slice(0, 3).forEach(item => stack.append(photoEl(item)));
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
    const refresh = () => {
      done.textContent = t('Seçimi uygula', 'Apply selection') + ' · ' + selected.length + '/24';
      for (const tile of grid.children) {
        const i = selected.indexOf(tile.dataset.id);
        tile.setAttribute('aria-pressed', String(i >= 0));
        tile.lastChild.textContent = i < 0 ? '+' : String(i + 1);
      }
    };
    function addTile(item) {
      const tile = button('', () => {
        const i = selected.indexOf(item.id);
        if (i >= 0) selected.splice(i, 1);
        else if (selected.length < 24) selected.push(item.id);
        else { note.textContent = t('En fazla 24 fotoğraf seçebilirsin.', 'Choose up to 24 photos.'); return; }
        note.textContent = ''; refresh();
      }, 'pf-tile');
      // The portal's double-tap guard distinguishes buttons by DOM id.
      tile.id = 'pf-pick-' + item.id;
      tile.dataset.id = item.id;
      tile.append(photoEl(item), el('span', ''));
      grid.append(tile);
    }
    state.library.forEach(item => addTile(item));
    if (!state.library.length) {
      note.textContent = t(
        'Henüz yüklenmiş fotoğrafın yok. Önce Uzman Akışı bölümünden işlem öncesi/sonrası fotoğraflarını yükle.',
        'No uploaded photos yet. Upload your before/after procedure photos in Expert Feed first.'
      );
    }
    modal.append(
      el('p', '', t(
        'Yüklediğin işlem fotoğraflarını göstermek istediğin sırayla seç. İlk seçim kapak fotoğrafın olur.',
        'Tap your uploaded procedure photos in display order. The first becomes your cover photo.'
      )),
      note,
      grid,
      done
    );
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
      field.type = 'text';
      field.maxLength = 45;
      field.required = true;
      field.autocomplete = 'off';
      field.spellcheck = false;
      field.enterKeyHint = 'done';
      field.setAttribute('autocapitalize', 'words');
      field.placeholder = t('İşlem adı', 'Service name');
      field.setAttribute('aria-label', field.placeholder);
      const ok = el('button', 'pf-pill-ok');
      ok.type = 'submit';
      ok.setAttribute('aria-label', t('Ekle', 'Add'));
      ok.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>';
      const cancel = () => { pill.replaceWith(add); };
      const close = button('', cancel, 'pf-pill-cancel');
      close.setAttribute('aria-label', t('İptal', 'Cancel'));
      close.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>';
      field.oninput = () => ok.classList.toggle('is-ready', Boolean(field.value.trim()));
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
      pill.append(field, ok, close);
      add.replaceWith(pill);
      field.focus({ preventScroll: true });
    }, 'pf-new');
    chips.append(add);
  }
  async function save(published) {
    if (busy) return;
    if (published && !state.published && !confirm(t(
      'Adın, profil görselin, uzmanlık durumun, seçtiğin işlemler ve seçtiğin işlem fotoğrafları herkese açık olacak. Yayınlansın mı?',
      'Publish your name, portrait, expert status, selected services and selected procedure photos?'))) return;
    busy = true; root.inert = true;
    status.textContent = t('Kaydediliyor…', 'Saving…');
    try {
      const { media, services, custom_services, instagram } = state;
      const withdrawing = state.published && !published;
      const result = await fetchJSON('/api/portfolio', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(withdrawing ? { published: false } : { media, services, custom_services, instagram: instagram || '', published })
      });
      Object.assign(state, result);
      if (typeof state.instagram === 'string') igInput.value = state.instagram;
      const pending = withdrawing && dirty;
      dirty = false; renderActions();
      if (pending) changed();
      else if (published) showToast(t('Portföy kaydedildi ve yayınlandı.', 'Portfolio saved and published.'));
      else if (withdrawing) showToast(t('Portföy yayından kaldırıldı.', 'Portfolio unpublished.'));
    } catch {
      status.textContent = t('Kaydedilemedi. Tekrar dene.', 'Save failed. Please retry.');
    } finally {
      busy = false; root.inert = false;
    }
  }
  function renderActions() {
    actions.replaceChildren();
    status.textContent = state.published
      ? t('Yayında · Profil sayfan herkese açık', 'Published · Your profile page is live')
      : t('Henüz yayınlanmadı', 'Not published yet');

    actions.append(button(t('Kaydet ve yayınla', 'Save & publish'), () => save(true), 'pf-primary'));

    if (state.published && state.slug) {
      const settings = el('details', 'pf-settings');
      const summary = el('summary', '', t('Yayın ayarları', 'Publishing settings'));
      const body = el('div', 'pf-settings-body');
      const link = el('a', '', t('Profilimi aç ↗', 'View profile ↗'));
      link.href = 'https://www.shiningbrowsacademy.com/experts/' + state.slug;
      link.target = '_blank';
      link.rel = 'noopener';
      const copy = button(t('Bağlantıyı kopyala', 'Copy link'), async () => {
        try {
          await navigator.clipboard.writeText(link.href);
          showToast(t('Bağlantı kopyalandı', 'Link copied'));
        } catch {
          status.textContent = link.href;
        }
      });
      const unpublish = button(t('Yayından kaldır', 'Unpublish'), () => save(false), 'pf-danger');
      body.append(link, copy, unpublish);
      settings.append(summary, body);
      actions.append(settings);
    }
  }
  function syncPhotos(photos) {
    if (!state || !Array.isArray(photos)) return;
    state.library = photos.map(p => ({ id: 'p:' + p.id, url: p.image_url, kind: 'image' }));
    state.media = state.media.filter(mediaFor);
    renderStrip();
  }
  async function open() {
    if (state) return;
    root.hidden = false;
    root.textContent = t('Portföy yükleniyor…', 'Loading portfolio…');
    try {
      state = await fetchJSON('/api/portfolio');
      igInput.value = state.instagram || '';
      heading.replaceChildren(el('h3', '', t('Portföyüm', 'My portfolio')), count);
      root.replaceChildren(
        heading,
        el('p', '', t(
          'Yayınlamak istediğin işlem öncesi ve sonrası fotoğraflarını seç. Portföyden çıkardığın görseller Fotoğraflarım’da kalır.',
          'Choose the before and after procedure photos to publish. Removing a photo here keeps it in My Photos.'
        )),
        strip,
        services,
        chips,
        igHeading,
        igWrap,
        status,
        actions,
        modal
      );
      renderStrip(); renderChips(); renderActions();
    } catch {
      state = null;
      root.replaceChildren(
        el('p', '', t('Portföy yüklenemedi.', 'Portfolio unavailable.')),
        button(t('Tekrar dene', 'Retry'), open)
      );
    }
  }
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
  window.portfolioEditor = { open, syncPhotos };
})();
