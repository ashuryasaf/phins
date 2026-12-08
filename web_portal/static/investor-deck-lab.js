/* Investor deck film.
   One 15-second scene per deck paragraph. The stream plays only the clips
   whose spoken line still matches the current plan. A missing clip is not
   a gap: the next stored scene follows. Charts and the founder portrait
   come from the plan, not from the generated frame. */
(function () {
    var STYLE_ID = 'investor-deck-lab-style';
    var mountedEditClicks = new WeakMap();

    function token() {
        try {
            return localStorage.getItem('phins_auth_token') ||
                localStorage.getItem('phins_token') ||
                sessionStorage.getItem('phins_token') || '';
        } catch (e) {
            return '';
        }
    }

    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function ensureStyle() {
        if (document.getElementById(STYLE_ID)) return;
        var style = document.createElement('style');
        style.id = STYLE_ID;
        style.textContent = [
            '.idl { color: inherit; font-family: Inter, "Segoe UI", sans-serif; }',
            '.idl-stage { margin: 0 0 14px; padding: 12px; border-radius: 14px; border: 1px solid rgba(227,191,111,0.45); background: rgba(6,13,31,0.35); }',
            '.idl-row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }',
            '.idl-btn { appearance: none; border: 1px solid rgba(227,191,111,0.7); background: linear-gradient(180deg,#f7e2a0,#e3bf6f); color: #071022; font-weight: 700; border-radius: 8px; padding: 7px 12px; cursor: pointer; }',
            '.idl-btn.secondary { background: transparent; color: inherit; font-weight: 600; }',
            '.idl-note { font-size: 12.5px; opacity: 0.88; margin: 0 0 8px; line-height: 1.45; }',
            '.idl-status { font-size: 12.5px; min-height: 1.2em; margin: 6px 0 0; }',
            '.idl-clips { display: grid; gap: 12px; }',
            '.idl-clip { display: grid; grid-template-columns: minmax(220px, 1.4fr) minmax(180px, 0.8fr); gap: 10px; padding: 10px; border-radius: 12px; border: 1px solid rgba(255,255,255,0.14); background: rgba(255,255,255,0.04); }',
            '.idl-clip.is-current { border-color: #e3bf6f; box-shadow: 0 0 0 1px rgba(227,191,111,0.45); }',
            '.idl-clip video { width: 100%; border-radius: 8px; background: #000; max-height: 280px; }',
            '.idl-side { display: flex; flex-direction: column; gap: 8px; min-width: 0; }',
            '.idl-side svg { width: 100%; height: auto; background: #fff; border-radius: 8px; }',
            '.idl-side img { width: 100%; max-height: 160px; object-fit: cover; border-radius: 8px; background: #0b1733; }',
            '.idl-caption { font-size: 12.5px; line-height: 1.4; grid-column: 1 / -1; }',
            '.idl-caption strong { font-family: "Space Grotesk", Inter, sans-serif; }',
            '.idl-slides { display: flex; flex-direction: column; gap: 14px; margin-top: 8px; }',
            '.idl-slide { padding: 12px; border-radius: 12px; border: 1px solid rgba(255,255,255,0.12); }',
            '.idl-slide h3 { margin: 0 0 4px; font-size: 15px; font-family: "Space Grotesk", Inter, sans-serif; }',
            '.idl-kicker { font-size: 12px; opacity: 0.8; margin: 0 0 8px; }',
            '.idl-paragraph { margin: 0 0 10px; padding-bottom: 10px; border-bottom: 1px solid rgba(255,255,255,0.08); }',
            '.idl-paragraph p { margin: 4px 0; font-size: 13px; line-height: 1.45; }',
            '.idl-paragraph label { display: block; font-size: 11px; letter-spacing: 0.04em; text-transform: uppercase; opacity: 0.75; margin-top: 6px; }',
            '.idl-paragraph input, .idl-paragraph select, .idl select { width: 100%; max-width: 520px; margin-top: 3px; }',
            '.idl.is-he .idl-paragraph p, .idl.is-he .idl-caption, .idl.is-he h3 { direction: rtl; text-align: right; }',
            '@media (max-width: 720px) { .idl-clip { grid-template-columns: 1fr; } }'
        ].join('\n');
        document.head.appendChild(style);
    }

    function authHeaders(json) {
        var headers = { 'Authorization': 'Bearer ' + token() };
        if (json) headers['Content-Type'] = 'application/json';
        return headers;
    }

    var deckBlobs = {};
    function warmDeckMedia(src) {
        if (!src || src.indexOf('/deck-media/') !== 0 || !token()) return Promise.resolve('');
        var slot = deckBlobs[src];
        if (slot && slot.url) return Promise.resolve(slot.url);
        if (slot && slot.pending) return slot.pending;
        slot = {};
        deckBlobs[src] = slot;
        slot.pending = fetch(src, { headers: { Authorization: 'Bearer ' + token() }, credentials: 'same-origin' })
            .then(function (response) {
                if (!response.ok) throw new Error('closed');
                return response.blob();
            })
            .then(function (blob) {
                slot.url = URL.createObjectURL(blob);
                return slot.url;
            })
            .catch(function (err) {
                delete deckBlobs[src];
                throw err;
            });
        return slot.pending;
    }
    function resolvedDeckUrl(src) {
        var slot = src && deckBlobs[src];
        return slot && slot.url ? slot.url : '';
    }
    function mediaSrcAttr(src) {
        if (!src) return '';
        var ready = resolvedDeckUrl(src);
        if (ready) return 'src="' + esc(ready) + '"';
        if (src.indexOf('/deck-media/') === 0 && token()) return 'data-deck-src="' + esc(src) + '"';
        return 'src="' + esc(src) + '"';
    }
    function openDeckMedia(node) {
        if (!node) return Promise.resolve();
        var src = node.getAttribute('data-deck-src') || '';
        if (!src) {
            var live = node.getAttribute('src') || '';
            if (live.indexOf('/deck-media/') === 0) src = live;
        }
        if (!src || src.indexOf('/deck-media/') !== 0 || !token()) return Promise.resolve();
        node.removeAttribute('src');
        node.setAttribute('data-deck-src', src);
        if (typeof node.load === 'function') node.load();
        return warmDeckMedia(src).then(function (url) {
            if (!url || node.getAttribute('data-deck-src') !== src) return;
            node.removeAttribute('data-deck-src');
            node.src = url;
        });
    }

    function playableUrl(url) {
        var text = String(url || '').trim();
        if (!text || text.indexOf('data:') === 0) return '';
        if (text.indexOf('/') === 0 && text.indexOf('//') !== 0 && text.indexOf('\\') === -1) return text;
        if (/^https?:\/\//i.test(text)) return text;
        return '';
    }

    function chartSvg(data, chartId) {
        if (!chartId || !data.charts || !data.charts[chartId]) return '';
        var svg = String(data.charts[chartId].svg || '');
        if (svg.indexOf('<svg') !== 0 && svg.indexOf('<svg') === -1) return '';
        return svg;
    }

    function armClip(video) {
        if (!video || video.dataset.armed === '1') return;
        // A later scene starts from the previous clip's ended event, which is
        // not a user gesture. play() has to run in this click, even while the
        // authorized bytes are still loading. A muted play() after that fetch
        // does not unlock unmuted playback, and marking it armed would skip
        // a second click.
        if (!video.getAttribute('src')) {
            var deckSrc = video.getAttribute('data-deck-src') || '';
            var ready = resolvedDeckUrl(deckSrc);
            if (ready) {
                video.removeAttribute('data-deck-src');
                video.src = ready;
            }
        }
        var hasSrc = !!video.getAttribute('src');
        video.muted = true;
        try {
            var pending = video.play();
            video.pause();
            try { video.currentTime = 0; } catch (e) { /* metadata not in yet */ }
            video.muted = false;
            if (hasSrc) video.dataset.armed = '1';
            if (pending && pending.catch) pending.catch(function () {});
        } catch (e) {
            video.muted = false;
        }
    }

    function armOtherClips(state, currentIndex) {
        state.clips.forEach(function (clip, index) {
            if (index === currentIndex) return;
            armClip(clip.querySelector('video'));
        });
    }

    function renderStream(root, data, state) {
        var host = root.querySelector('[data-idl-stream]');
        if (!host) return;
        var stream = (Array.isArray(data.stream) ? data.stream : []).filter(function (scene) {
            return playableUrl(scene && scene.playback_url);
        });
        if (!stream.length) {
            host.innerHTML = deckLang(root) === 'he'
                ? '<p class="idl-note">עדיין אין סצנות מצולמות לתוכנית זו. פסקה מצטרפת לסרט רק אחרי שהקליפ שלה (15 שניות) נשמר והשורה המדוברת שלה עדיין תואמת את התוכנית. פסקה בלי קליפ מדולגת.</p>'
                : '<p class="idl-note">No filmed scenes for this plan yet. A paragraph joins the film only after its 15-second clip is stored and its spoken line still matches the plan. A paragraph without a clip is skipped.</p>';
            state.clips = [];
            return;
        }
        stream.forEach(function (scene) {
            warmDeckMedia(playableUrl(scene && scene.playback_url));
            warmDeckMedia(playableUrl(scene && scene.reference_url));
        });
        host.innerHTML = stream.map(function (scene, index) {
            var chart = chartSvg(data, scene.chart_id);
            var photo = scene.photo_url ? '<img alt="Founder portrait" src="' + esc(scene.photo_url) + '" data-idl-photo>' : '';
            var referenceSrc = playableUrl(scene.reference_url);
            var reference = referenceSrc
                ? '<img alt="Scene photo" ' + mediaSrcAttr(referenceSrc) + '>'
                : '';
            var aside = chart || photo || reference
                ? '<div class="idl-side">' + chart + photo + reference + '</div>'
                : '';
            var src = playableUrl(scene.playback_url);
            return '<article class="idl-clip" data-stream-index="' + index + '">' +
                '<video playsinline webkit-playsinline preload="' + (index === 0 ? 'auto' : 'metadata') + '" ' + mediaSrcAttr(src) + '></video>' +
                aside +
                '<div class="idl-caption"><strong>Slide ' + esc(scene.slide_no) + ' · ' + esc(scene.slide_title) +
                '</strong><br>Paragraph ' + esc(scene.paragraph_no) + ' of ' + esc(scene.paragraph_count) +
                ' · 15 seconds' +
                (scene.presenter_label ? '<br>Presenter · ' + esc(scene.presenter_label) : '') +
                '<br>Spoken · ' + esc(scene.script || scene.sealed_narration || '') +
                '<br>On the slide · ' + esc(scene.narration) + '</div></article>';
        }).join('');
        host.querySelectorAll('[data-deck-src], video[src^="/deck-media/"], img[src^="/deck-media/"]').forEach(openDeckMedia);
        host.querySelectorAll('[data-idl-photo]').forEach(function (img) {
            img.addEventListener('error', function () { img.remove(); });
        });
        state.clips = Array.prototype.slice.call(host.querySelectorAll('.idl-clip'));
        state.clips.forEach(function (clip, index) {
            var video = clip.querySelector('video');
            if (!video) return;
            video.addEventListener('ended', function () {
                if (state.cursor === index && index + 1 < state.clips.length) playAt(state, index + 1);
            });
            video.addEventListener('error', function () {
                if (video.getAttribute('data-deck-src')) return;
                if (state.cursor === index && state.root) {
                    setStatus(state.root, 'A clip could not be played. The library file was not changed.');
                }
            });
        });
    }

    function playAt(state, index) {
        if (!state.clips.length || index < 0 || index >= state.clips.length) return;
        state.cursor = index;
        state.blocked = false;
        state.clips.forEach(function (clip, clipIndex) {
            clip.classList.toggle('is-current', clipIndex === index);
            var node = clip.querySelector('video');
            if (!node) return;
            if (clipIndex !== index && !node.paused) node.pause();
        });
        var current = state.clips[index];
        var video = current.querySelector('video');
        if (!video) return;
        var upcoming = state.clips[index + 1];
        if (upcoming) {
            var nextVideo = upcoming.querySelector('video');
            if (nextVideo) nextVideo.preload = 'auto';
        }
        if (current.scrollIntoView) current.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        video.muted = false;
        var generation = (state.generation || 0) + 1;
        state.generation = generation;
        var startPlayback = function () {
            if (state.generation !== generation || !video.getAttribute('src')) return;
            video.muted = false;
            var played = video.play();
            if (played && played.catch) {
                played.catch(function (err) {
                    if (state.generation !== generation) return;
                    if (err && err.name === 'AbortError') return;
                    state.blocked = true;
                    if (state.root) setStatus(state.root, 'The film stopped. Press Play the film to continue.');
                });
            }
        };
        if (video.getAttribute('src')) startPlayback();
        else {
            state.blocked = true;
            if (state.root) setStatus(state.root, 'The film is still loading. Press Play the film again.');
            openDeckMedia(video).then(function () {
                if (state.generation !== generation) return;
                if (video.getAttribute('src') && state.root) setStatus(state.root, 'Press Play the film.');
            }).catch(function () {
                if (state.generation !== generation) return;
                if (state.root) setStatus(state.root, 'A clip could not be played. The library file was not changed.');
            });
        }
    }

    function groupSlides(scenes) {
        var slides = [];
        var index = {};
        (scenes || []).forEach(function (scene) {
            var key = String(scene.slide_no);
            if (!index[key]) {
                index[key] = {
                    slide_no: scene.slide_no,
                    slide_title: scene.slide_title,
                    kicker: scene.kicker,
                    chart_id: scene.chart_id,
                    photo_url: scene.photo_url,
                    paragraphs: []
                };
                slides.push(index[key]);
            }
            index[key].paragraphs.push(scene);
        });
        return slides;
    }

    function imageOptions(images, selected) {
        var list = [];
        try { list = (typeof images === 'function' ? images() : images) || []; } catch (e) { list = []; }
        var html = '<option value="">No library photo</option>';
        list.filter(function (asset) { return asset && asset.type === 'image'; }).forEach(function (asset) {
            var id = String(asset.id || '');
            html += '<option value="' + esc(id) + '"' + (id === selected ? ' selected' : '') + '>' +
                esc(asset.name || id) + '</option>';
        });
        if (selected && html.indexOf('value="' + esc(selected) + '"') === -1) {
            html += '<option value="' + esc(selected) + '" selected>Missing image ' + esc(selected) + '</option>';
        }
        return html;
    }

    function syncImages(target, images) {
        if (!target || !target.querySelectorAll) return;
        target.querySelectorAll('select[data-idl-photo-select]').forEach(function (select) {
            select.innerHTML = imageOptions(images, select.value);
        });
    }

    function renderEditor(root, data, images) {
        var host = root.querySelector('[data-idl-editor]');
        if (!host) return;
        var engines = Array.isArray(data.engines) ? data.engines : [];
        var engineHtml = engines.length
            ? '<label>Engine <select data-idl-engine>' + engines.map(function (engine) {
                return '<option value="' + esc(engine.id) + '">' + esc(engine.label) + ' · 15s</option>';
            }).join('') + '</select></label>'
            : '<p class="idl-note">No connected engine can hold a 15-second scene.</p>';
        var slides = groupSlides(data.scenes).map(function (slide) {
            var chart = chartSvg(data, slide.chart_id);
            var photo = slide.photo_url ? '<img alt="Founder portrait" src="' + esc(slide.photo_url) + '" data-idl-photo>' : '';
            var paragraphs = slide.paragraphs.map(function (scene) {
                var state = !scene.integrity_ok
                    ? 'Checksum mismatch. Reset this paragraph before sending.'
                    : scene.in_stream
                        ? 'In the film.'
                        : scene.last_asset_id
                            ? 'A clip is stored for an earlier plan and is not in the film.'
                            : 'Not filmed.';
                return '<div class="idl-paragraph" data-scene="' + esc(scene.scene_key) + '">' +
                    '<p><strong>Paragraph ' + esc(scene.paragraph_no) + '</strong> · ' + esc(state) +
                    (scene.presenter_label ? ' · ' + esc(scene.presenter_label) : '') + '</p>' +
                    '<p>Spoken · ' + esc(scene.script || '') + '</p>' +
                    '<p>On the slide · ' + esc(scene.narration) + '</p>' +
                    '<label>Theme <input data-idl-theme maxlength="240" value="' + esc(scene.theme) + '" placeholder="Optional setting, unspoken"></label>' +
                    '<label>Library photo <select data-idl-photo-select>' + imageOptions(images, scene.reference_image_asset_id) + '</select></label>' +
                    '<div class="idl-row">' +
                    '<button type="button" class="idl-btn" data-idl-send="' + esc(scene.scene_key) + '">Film 15s</button>' +
                    '<button type="button" class="idl-btn secondary" data-idl-reassign="' + esc(scene.scene_key) + '">New presenter</button>' +
                    '<button type="button" class="idl-btn secondary" data-idl-reset="' + esc(scene.scene_key) + '">Reset</button>' +
                    '</div></div>';
            }).join('');
            return '<section class="idl-slide"><h3>Slide ' + esc(slide.slide_no) + ' · ' + esc(slide.slide_title) +
                ' · ' + slide.paragraphs.length + ' paragraph' + (slide.paragraphs.length === 1 ? '' : 's') + '</h3>' +
                (slide.kicker ? '<p class="idl-kicker">' + esc(slide.kicker) + '</p>' : '') +
                (chart || photo ? '<div class="idl-side">' + chart + photo + '</div>' : '') +
                paragraphs + '</section>';
        }).join('');
        host.innerHTML = engineHtml + '<div class="idl-slides">' + slides + '</div>';
        host.querySelectorAll('[data-idl-photo]').forEach(function (img) {
            img.addEventListener('error', function () { img.remove(); });
        });
    }

    function setStatus(root, text) {
        var node = root.querySelector('[data-idl-status]');
        if (node) node.textContent = text || '';
    }

    function selectedEngine(root, data) {
        var select = root.querySelector('[data-idl-engine]');
        var id = select ? select.value : '';
        var engines = Array.isArray(data.engines) ? data.engines : [];
        for (var i = 0; i < engines.length; i += 1) {
            if (engines[i].id === id) return engines[i];
        }
        return engines[0] || null;
    }

    function sceneFields(root, sceneKey) {
        var block = root.querySelector('[data-scene="' + sceneKey + '"]');
        return {
            theme: block ? (block.querySelector('[data-idl-theme]') || {}).value || '' : '',
            reference_image_asset_id: block ? (block.querySelector('[data-idl-photo-select]') || {}).value || '' : ''
        };
    }

    function deckLang(root) {
        return root && root.dataset && root.dataset.idlLang === 'he' ? 'he' : 'en';
    }

    // The reinsurer meeting deck (Swiss Re Israel, 16 December 2026) runs on
    // the same scene machinery under its own routes and page.
    function deckOf(root) {
        var deck = root && root.dataset && root.dataset.idlDeck;
        return deck === 'reinsurer' || deck === 'frishman' ? deck : 'investor';
    }

    function apiBase(root) {
        var deck = deckOf(root);
        if (deck === 'reinsurer') return '/api/admin/media/reinsurer-deck';
        if (deck === 'frishman') return '/api/admin/media/frishman-deck';
        return '/api/admin/media/investor-deck';
    }

    async function refresh(root, mode, images, state) {
        var lang = deckLang(root);
        var response = await fetch(apiBase(root) + '?lang=' + encodeURIComponent(lang), { headers: authHeaders(false) });
        var data = await response.json();
        if (!response.ok) throw new Error(data.error || 'The deck could not be loaded');
        state.data = data;
        var hash = data.plan && data.plan.content_hash ? String(data.plan.content_hash).slice(0, 12) : '';
        var source = data.plan && data.plan.factors_source ? data.plan.factors_source : '';
        setStatus(root, lang === 'he'
            ? (data.stream_count || 0) + ' סצנות בסרט · ' + (data.scene_count || 0) + ' פסקאות · תוכנית ' +
                source + (hash ? ' · ' + hash : '')
            : (data.stream_count || 0) + ' scene' + ((data.stream_count === 1) ? '' : 's') +
                ' in the film · ' + (data.scene_count || 0) + ' paragraphs · plan ' +
                source + (hash ? ' · ' + hash : '')
        );
        renderStream(root, data, state);
        if (mode === 'edit') renderEditor(root, data, images);
        return data;
    }

    async function postScene(root, mode, images, state, path, sceneKey, extra) {
        var fields = sceneFields(root, sceneKey);
        var body = Object.assign({
            scene_key: sceneKey,
            theme: fields.theme,
            reference_image_asset_id: fields.reference_image_asset_id,
            poll_mode: 'poll',
            auto_publish_to_hero: false
        }, extra || {});
        if (path.indexOf('/send') !== -1) {
            var engine = selectedEngine(root, state.data || {});
            if (!engine) throw new Error('Choose a 15-second engine');
            body.engine_id = engine.id;
            body.provider = engine.provider;
            body.provider_model = engine.model;
        }
        setStatus(root, path.indexOf('/send') !== -1 ? 'Sending the paragraph…' : 'Saving…');
        var response = await fetch(path, {
            method: 'POST',
            headers: authHeaders(true),
            body: JSON.stringify(body)
        });
        var data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Request failed');
        await refresh(root, mode, images, state);
        return data;
    }

    function mount(target, options) {
        if (!target) return;
        ensureStyle();
        var priorClick = mountedEditClicks.get(target);
        if (priorClick) {
            target.removeEventListener('click', priorClick);
            mountedEditClicks.delete(target);
        }
        var mode = options && options.mode === 'edit' ? 'edit' : 'watch';
        var images = options && options.images;
        var requested = options && options.deck;
        var deck = requested === 'reinsurer' || requested === 'frishman' ? requested : 'investor';
        var lang = options && options.lang === 'he' ? 'he' : 'en';
        target.dataset.idlLang = lang;
        target.dataset.idlDeck = deck;
        var state = { clips: [], cursor: 0, data: null, root: target, blocked: false };
        var presentPage = deck === 'reinsurer'
            ? (lang === 'he' ? '/reinsurer-deck.he.html' : '/reinsurer-deck.html')
            : deck === 'frishman'
                ? (lang === 'he' ? '/frishman-deck.he.html' : '/frishman-deck.html')
            : (lang === 'he' ? '/investor-deck.he.html' : '/investor-deck.html');
        var presentPath = presentPage + (mode === 'edit' ? '?edit=1' : '');
        var note = deck === 'reinsurer'
            ? (lang === 'he'
                ? 'Swiss Re ישראל · 16 בדצמבר 2026. סצנה של 15 שניות לכל פסקה של מצגת הפגישה. השורה המדוברת היא הפסקה כפי שהתוכנית ממלאת אותה, כולל הנתונים. דבר אינו נוסף סביבה. חותם עברי לעולם אינו מחליף חותם אנגלי.'
                : 'Swiss Re Israel · 16 December 2026. One 15-second scene per paragraph of the meeting deck. The film plays the scenes that exist, in order, and skips the rest. Charts are the plan’s own, shown beside the clip. The spoken line is the paragraph as the plan fills it, including its figures.')
            : deck === 'frishman'
                ? (lang === 'he'
                    ? 'ד״ר אודי פרישמן · 13 בדצמבר 2026. סצנה של 15 שניות לכל פסקה. השורה המדוברת היא הפסקה כפי שהתוכנית ממלאת אותה, כולל הנתונים. דבר אינו נוסף סביבה, והתוכנית אינה נכתבת.'
                    : 'Dr. Udi Frishman · 13 December 2026. One 15-second scene per paragraph. The spoken line is the paragraph as the plan fills it, including its figures. Nothing is added around it, and the plan is not written.')
            : lang === 'he'
                ? 'חלק ב׳, סצנה של 15 שניות לכל פסקה. השורה המדוברת היא הפסקה העברית של המצגת, כולל הנתונים. דבר אינו נוסף סביבה.'
                : 'Part II, one 15-second scene per paragraph. The film plays the scenes that exist, in order, and skips the rest. Charts and the founder portrait are the plan’s own, shown beside the clip. The spoken line is the paragraph as the plan fills it, including its figures.';
        var langButtons =
            '<button type="button" class="idl-btn secondary" data-idl-lang="en">English</button>' +
            '<button type="button" class="idl-btn secondary" data-idl-lang="he">עברית</button>';
        var presentLabel = deck === 'reinsurer'
            ? (lang === 'he' ? 'הצגת מצגת Swiss Re' : 'Present the Swiss Re deck')
            : deck === 'frishman'
                ? (lang === 'he' ? 'הצגת מצגת פרישמן' : 'Present the Frishman deck')
            : 'Present the 13 slides';
        var labLink = deck === 'reinsurer' ? '/admin-media.html#reinsurer-deck'
            : deck === 'frishman' ? '/admin-media.html#frishman-deck' : '/admin-media.html#investor-deck';
        target.innerHTML = '<div class="idl' + (lang === 'he' ? ' is-he' : '') + '">' +
            '<div class="idl-stage">' +
            '<p class="idl-note">' + note + '</p>' +
            '<div class="idl-row"><button type="button" class="idl-btn" data-idl-play>Play the film</button>' +
            langButtons +
            '<a class="idl-btn secondary" href="' + presentPath + '">' + presentLabel + '</a>' +
            (mode === 'watch' ? '<a class="idl-btn secondary" href="' + labLink + '">Open the deck lab</a>' : '') +
            '</div><div data-idl-stream></div><p class="idl-status" data-idl-status>Loading the deck…</p></div>' +
            (mode === 'edit' ? '<div data-idl-editor></div>' : '') +
            '</div>';
        var play = target.querySelector('[data-idl-play]');
        if (play) play.addEventListener('click', function () {
            var index = state.blocked ? state.cursor : 0;
            armOtherClips(state, index);
            var currentClip = state.clips[index];
            var currentVideo = currentClip && currentClip.querySelector('video');
            // The clip about to start is not in armOtherClips. Unlock it in
            // this click too when its blob is not on the element yet, without
            // rewinding a clip that already has a source.
            if (currentVideo && !currentVideo.getAttribute('src')) armClip(currentVideo);
            playAt(state, index);
        });
        target.querySelectorAll('[data-idl-lang]').forEach(function (button) {
            button.addEventListener('click', function () {
                var next = button.getAttribute('data-idl-lang') === 'he' ? 'he' : 'en';
                if (next === deckLang(target)) return;
                mount(target, { mode: mode, images: images, lang: next, deck: deck });
                if (options && typeof options.onLang === 'function') options.onLang(next);
            });
        });
        if (mode === 'edit') {
            var onEditClick = function (event) {
                var send = event.target && event.target.getAttribute && event.target.getAttribute('data-idl-send');
                var reassign = event.target && event.target.getAttribute && event.target.getAttribute('data-idl-reassign');
                var reset = event.target && event.target.getAttribute && event.target.getAttribute('data-idl-reset');
                var sceneKey = send || reassign || reset;
                if (!sceneKey) return;
                var path = reset ? apiBase(target) : apiBase(target) + '/send';
                var extra = reset ? { reset: true } : (reassign ? { reassign_presenter: true } : {});
                postScene(target, mode, images, state, path, sceneKey, extra).then(function (data) {
                    setStatus(target, data.message || 'Saved.');
                }).catch(function (err) {
                    setStatus(target, err.message || 'Request failed');
                });
            };
            mountedEditClicks.set(target, onEditClick);
            target.addEventListener('click', onEditClick);
        }
        refresh(target, mode, images, state).catch(function (err) {
            setStatus(target, err.message || 'The deck could not be loaded');
        });
    }

    window.InvestorDeckLab = { mount: mount, syncImages: syncImages };
})();
