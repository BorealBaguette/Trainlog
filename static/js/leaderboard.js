// The leaderboard pages: people ranked on one measure (initLeaderboard), and people
// ranked per country on their rail coverage (initCoverageLeaderboard). Styles in styles/leaderboard.css.

const LB_PAGE = 50;
const LB_FLAGS = 8;
// Modes with their own colour in the overall board's bars; the rest are "other"
const LB_MODES = ['train', 'air', 'bus', 'tram', 'metro', 'ferry'];

const lbNumber = n => Number(n || 0).toLocaleString();

function lbName(username, data, cfg, cls = '') {
    const safe = sanitize(username);
    if (data.non_public_users.includes(username)) return `<span class="lb-name ${cls}">${safe}</span>`;
    return `<a class="lb-name ${cls}" href="${cfg.publicUrl}${encodeURIComponent(username)}">${safe}</a>`;
}

const lbAvatar = username => `<span class="user-avatar" data-username="${sanitize(username)}" aria-hidden="true"></span>`;

const LB_MEDALS = { 1: 'fa-trophy', 2: 'fa-medal', 3: 'fa-award' };

function lbRank(rank, medals = true) {
    if (!medals || rank > 3) return `<span class="lb-rank">${rank}</span>`;
    return `<span class="lb-rank lb-medal lb-medal-${rank}"><i class="fa-solid ${LB_MEDALS[rank]}" aria-hidden="true"></i>`
         + `<span class="visually-hidden">${rank}</span></span>`;
}

const lbMessage = text => `<div class="lb-message">${sanitize(text)}</div>`;

function lbMonth(date) {
    return new Intl.DateTimeFormat(langId, { year: 'numeric', month: 'short', timeZone: 'UTC' }).format(new Date(date));
}

// What each board shows, its default ranking first. `asc`: the lowest value wins;
// `info`: shown on the rows but not to rank on; `gauge`: a place on a scale, not a bar.
function lbMetrics(type, L) {
    const km = { key: 'length', icon: 'bi bi-rulers', label: L.length, format: v => `${mToKm(v || 0)} km` };
    const trips = { key: 'trips', icon: 'bi bi-signpost-split', label: L.trips, format: lbNumber };
    return {
        world_squares: [{ key: 'percent', icon: 'bi bi-percent', label: L.percent, format: v => `${v.toFixed(2)}%` }],
        countries: [{ key: 'country_count', icon: 'bi bi-flag', label: L.countries, format: lbNumber }],
        aircraft: [
            { key: 'models', icon: 'fa-solid fa-plane', label: L.models, format: lbNumber },
            { key: 'families', icon: 'bi bi-collection', label: L.families, format: lbNumber },
        ],
        carbon: [
            { key: 'carbon_per_km', icon: 'bi bi-speedometer2', label: L.carbonPerKm, asc: true, gauge: true, format: v => `${lbNumber(Math.round(v * 1000))} g/km` },
            {
                key: 'total_carbon', icon: 'fa-solid fa-leaf', label: L.carbon, noMedals: true,
                format: v => v >= 1000
                    ? `${(v / 1000).toLocaleString(undefined, { maximumFractionDigits: 1 })} t`
                    : `${lbNumber(Math.round(v))} kg`,
            },
            { ...km, key: 'total_distance', info: true },
            { ...trips, info: true },
        ],
    }[type] || [km, trips];
}

// The people on the board: those with nothing to rank are left out
function lbEntries(type, data) {
    const rows = data.leaderboard_data;
    if (type === 'world_squares') {
        return rows.flatMap(r => r.data).flatMap(g => g.usernames.map(username => ({ username, percent: g.percent })));
    }
    if (type === 'countries') return rows.filter(u => u.country_count);
    if (type === 'aircraft') return rows;
    return rows.filter(u => u.trips >= (type === 'carbon' ? 10 : 1));
}

function initLeaderboard(cfg) {
    const L = cfg.labels;
    const metrics = lbMetrics(cfg.type, L);
    const $id = id => document.getElementById(id);
    const list = $id('lbList'), more = $id('lbMore'), meBar = $id('lbMe'), hint = $id('lbHint');
    if (hint) new bootstrap.Tooltip(hint, { trigger: 'hover focus', placement: 'bottom' });
    let data, map, entries, metric = metrics[0], reversed = false, rows = [], shown = 0, max = 0;

    // Pictures are asked for when their page of rows comes into view
    const pictures = new IntersectionObserver(seen => seen.forEach(s => {
        if (!s.isIntersecting) return;
        pictures.unobserve(s.target);
        paintUserAvatars(s.target, cfg.avatarsUrl);
    }), { rootMargin: '200px' });

    const meVisible = new IntersectionObserver(seen => {
        meBar.classList.toggle('lb-me-off', seen[seen.length - 1].isIntersecting);
    });

    function bar(entry) {
        const value = Number(entry[metric.key] || 0);
        const width = max ? Math.min(100, value / max * 100) : 0;
        if (metric.gauge) return `<div class="lb-bar lb-gauge"><span style="left:${width}%"></span></div>`;
        if (!entry.modes) return `<div class="lb-bar"><span style="width:${width}%"></span></div>`;
        const parts = LB_MODES.map(mode => [mode, Number(entry.modes[mode]?.[metric.key] || 0)]);
        parts.push(['other', Math.max(0, value - parts.reduce((sum, [, v]) => sum + v, 0))]);
        return `<div class="lb-bar"><div class="lb-stack" style="width:${width}%">` + parts
            .filter(([, v]) => v > value * 0.005)
            .map(([mode, v]) => {
                const label = sanitize(`${L[mode]}: ${metric.format(v)}`);
                return `<span style="flex-grow:${v / value * 100};background:var(--lb-${mode})" title="${label}"></span>`;
            }).join('') + '</div></div>';
    }

    const flags = (codes, open) => codes.slice(0, open ? codes.length : LB_FLAGS).map(cc => getTooltipNew(cc)).join('');

    // The boards whose rows open on a map: countries for everyone, squares for those the viewer may see
    const hasMap = entry => Boolean(entry.countries_visited)
        || (cfg.type === 'world_squares' && Boolean(map) && data.squares_shared.includes(entry.username));

    function mapHTML(entry) {
        const codes = entry.countries_visited || [];
        const rest = codes.length - LB_FLAGS;
        return `<div class="lb-flags"><span class="lb-flag-set">${flags(codes)}</span>
                <button type="button" class="lb-chip" aria-expanded="false" aria-label="${sanitize(metric.label)}">${
                    rest > 0 ? `<span>+${rest}</span> ` : ''}<i class="bi bi-chevron-down" aria-hidden="true"></i></button></div>
            <div class="lb-map"></div>`;
    }

    const squares = new Map();
    // What the squares only flown over add to someone's percentage, once known
    const flown = new Map();
    const flownHTML = name => flown.has(name) ? `<small class="lb-plus">+${flown.get(name).toFixed(2)}%</small>` : '';

    function loadSquares(name) {
        if (!squares.has(name)) {
            squares.set(name, Promise.resolve($.getJSON(cfg.squaresUrl + encodeURIComponent(name))).then(found => {
                flown.set(name, found.air.length / (180 * 360) * 100);
                list.querySelectorAll('.lb-row').forEach(row => {
                    if (row.dataset.username !== name) return;
                    row.querySelector('.lb-plus')?.remove();
                    row.querySelector('.lb-value').insertAdjacentHTML('beforeend', flownHTML(name));
                });
                return found;
            }));
            squares.get(name).catch(() => squares.delete(name));
        }
        return squares.get(name);
    }

    // With the flights shown, those of the rows on screen are loaded, one person at a time as
    // the server may have to work them out
    const wanted = new Set();
    let loading = false;
    const flownRows = new IntersectionObserver(seen => {
        seen.forEach(s => wanted[s.isIntersecting ? 'add' : 'delete'](s.target.dataset.username));
        loadWanted();
    });

    async function loadWanted() {
        if (loading) return;
        loading = true;
        while (wanted.size) {
            const [name] = wanted;
            wanted.delete(name);
            await loadSquares(name).catch(() => {});
        }
        loading = false;
    }

    const withAir = () => $id('leaderboard-container').classList.contains('lb-with-air');

    function watchFlown(root) {
        root.querySelectorAll('.lb-row:has(.lb-map)').forEach(row => {
            if (!flown.has(row.dataset.username)) flownRows.observe(row);
        });
    }

    function fillMap(box, entry) {
        if (entry.countries_visited) {
            box.innerHTML = mapSVG(entry.countries_visited);
            return;
        }
        box.innerHTML = squaresSVG({ ground: [], air: [] });
        loadSquares(entry.username).then(found => { box.innerHTML = squaresSVG(found); }, () => {});
    }

    // A unit to a degree, north up. Cut off at the Arctic ocean, and before Antarctica for
    // those who haven't been.
    function squaresSVG({ ground, air }) {
        const row = i => 179 - Math.floor(i / 360);
        const path = cells => cells.map(i => `M${i % 360} ${row(i)}h1v1h-1z`).join('');
        const bottom = ground.some(i => row(i) >= 146) ? 180 : 146;
        return `<svg class="lb-squares" viewBox="0 6 360 ${bottom - 6}" role="img" aria-label="${sanitize(metric.label)}">
            <use href="#lb-land"/><path class="lb-flown" d="${path(air)}"/><path class="lb-visited" d="${path(ground)}"/>
            <rect class="lb-grid" width="360" height="180" fill="url(#lb-grid)"/></svg>`;
    }

    // Every map points at the same shapes, put once in the page
    function addShapes() {
        if (map.land) {
            document.body.insertAdjacentHTML('beforeend', `<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
                <path id="lb-land" d="${map.land}"/>
                <pattern id="lb-grid" width="1" height="1" patternUnits="userSpaceOnUse"><path d="M0 0H1M0 0V1"/></pattern></defs></svg>`);
            return;
        }
        document.body.insertAdjacentHTML('beforeend', `<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs><g id="lb-land">${
            Object.entries(map.paths).map(([cc, d]) => `<path id="lb-land-${cc}" d="${d}"/>`).join('')}</g></defs></svg>`);
    }

    function mapSVG(codes) {
        if (!map) return '';
        const visited = codes.filter(cc => map.paths[cc] || map.dots[cc]).map(cc => {
            const [x, y] = map.dots[cc] || [];
            return `<g><title>${sanitize(regionNames.of(cc))}</title>${map.paths[cc] ? `<use href="#lb-land-${cc}"/>` : ''}${
                map.dots[cc] ? `<circle cx="${x}" cy="${y}" r="5"/>` : ''}</g>`;
        }).join('');
        // Antarctica only for those who went
        const height = codes.includes('AQ') ? map.height : map.cropped;
        return `<svg viewBox="0 0 ${map.width} ${height}" role="img" aria-label="${sanitize(L.countries)}">
            <use href="#lb-land"/><g class="lb-visited">${visited}</g></svg>`;
    }

    function showPanel(row, entry, open) {
        const top = row.parentElement;
        top.querySelector('.lb-panel')?.remove();
        if (!open) return;
        top.querySelectorAll('.lb-open').forEach(other => {
            if (other === row) return;
            other.classList.remove('lb-open');
            other.querySelector('.lb-chip').setAttribute('aria-expanded', false);
        });
        const panel = document.createElement('li');
        panel.className = `lb-panel${entry.countries_visited ? '' : ' lb-panel-map'}`;
        panel.innerHTML = `<div class="lb-line">${lbAvatar(row.dataset.username)}${lbName(row.dataset.username, data, cfg)}</div>
            <div class="lb-map"></div><div class="lb-flags">${flags(entry.countries_visited || [], true)}</div>`;
        fillMap(panel.querySelector('.lb-map'), entry);
        top.append(panel);
        paintUserAvatars(panel, cfg.avatarsUrl);
        panel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }

    function toggleMap(row) {
        const entry = entries.find(e => e.username === row.dataset.username);
        if (!hasMap(entry)) return;
        const open = row.classList.toggle('lb-open');
        row.querySelector('.lb-chip').setAttribute('aria-expanded', open);
        // Side by side, the podium's cards are too narrow: theirs opens underneath
        if (row.closest('.lb-top') && window.matchMedia('(min-width: 768px)').matches) {
            showPanel(row, entry, open);
            return;
        }
        row.querySelector('.lb-flag-set').innerHTML = flags(entry.countries_visited || [], open);
        const box = row.querySelector('.lb-map');
        if (!box.firstChild) fillMap(box, entry);
    }

    function aircraft({ name, flights, image, credit }) {
        const title = `${name} (${lbNumber(flights)}×)${image ? ` · © ${credit}` : ''}`;
        return `<figure class="lb-craft" title="${sanitize(title)}">`
             + `${image ? `<img src="${sanitize(image)}" alt="" loading="lazy">` : ''}<figcaption>${sanitize(name)}</figcaption></figure>`;
    }

    // A bare number gets its icon, or the only one in sight would be the other measure's
    function valueHTML(entry) {
        const icon = metric.format === lbNumber && metrics.length > 1 ? `<i class="${metric.icon}" aria-hidden="true"></i> ` : '';
        return icon + metric.format(entry[metric.key]);
    }

    function rowHTML({ entry, rank }) {
        const favourite = entry.favourites?.[metric.key];
        const details = metrics.filter(m => m !== metric).map(m => [m.icon, m.label, m.format(entry[m.key])]);
        if ('last_modified' in entry) {
            details.push(['bi bi-clock-history', L.lastActive, entry.last_modified ? lbMonth(entry.last_modified) : '–']);
        }
        return `<li class="lb-row${entry.username === cfg.me ? ' lb-mine' : ''}" data-username="${sanitize(entry.username)}">
            ${lbRank(rank, !metric.noMedals)}${lbAvatar(entry.username)}
            ${lbName(entry.username, data, cfg, hasMap(entry) ? '' : 'stretched-link')}
            <span class="lb-value">${valueHTML(entry)}${flownHTML(entry.username)}</span>
            ${bar(entry)}
            ${hasMap(entry) ? mapHTML(entry) : ''}
            ${favourite ? aircraft(favourite) : ''}
            ${details.length ? `<div class="lb-sub">${details.map(([icon, label, value]) =>
                `<span title="${sanitize(label)}"><i class="${icon}" aria-hidden="true"></i><span class="visually-hidden">${sanitize(label)}</span> ${value}</span>`).join('')}</div>` : ''}
        </li>`;
    }

    function addRows(count, cls = '') {
        const page = document.createElement('ol');
        page.className = `lb-list ${cls}`;
        page.innerHTML = rows.slice(shown, shown + count).map(rowHTML).join('');
        list.append(page);
        if (withAir()) watchFlown(page);
        if (cls === 'lb-top') {
            page.querySelectorAll('.lb-map').forEach(box => {
                const { username } = box.closest('.lb-row').dataset;
                fillMap(box, entries.find(entry => entry.username === username));
            });
        }
        shown += count;
        more.hidden = shown >= rows.length;
        paintUserAvatars(page);
        pictures.observe(page);
        const mine = page.querySelector('.lb-mine');
        if (mine) meVisible.observe(mine);
    }
    const showPage = () => addRows(LB_PAGE);

    function render() {
        const sign = metric.asc ? 1 : -1;
        const value = entry => Number(entry[metric.key] || 0);
        const ranked = entries.slice()
            .sort((a, b) => sign * (value(a) - value(b)) || a.username.localeCompare(b.username))
            .map(entry => ({ entry, rank: 0 }));
        ranked.forEach((row, i) => {
            const previous = ranked[i - 1];
            row.rank = previous && value(previous.entry) === value(row.entry) ? previous.rank : i + 1;
        });
        max = ranked.reduce((m, row) => Math.max(m, value(row.entry)), 0);
        if (metric.gauge && ranked.length) {
            // A few extremes would push everyone else to one end: they share the last mark
            max = value(ranked[Math.floor((ranked.length - 1) * 0.95)].entry);
        }
        if (cfg.type === 'carbon') {
            $id('lbLegend').hidden = !metric.gauge;
            $id('lbLegend').innerHTML = `<span>${metric.format(0)}<i class="lb-gauge"></i>≥ ${metric.format(max)}</span>`;
        }

        const query = $id('lbSearch').value.trim().toLowerCase();
        rows = ranked.filter(row => row.entry.username.toLowerCase().includes(query));
        if (reversed) rows.reverse();

        pictures.disconnect();
        flownRows.disconnect();
        wanted.clear();
        meVisible.disconnect();
        shown = 0;
        list.innerHTML = rows.length ? '' : lbMessage(L.empty);
        more.hidden = true;
        if (!query && !reversed && !metric.noMedals && rows.length >= 3) addRows(3, 'lb-top');
        if (shown < rows.length) showPage();

        const mine = rows.find(row => row.entry.username === cfg.me);
        meBar.hidden = !mine;
        meBar.classList.remove('lb-me-off');
        if (mine) {
            meBar.innerHTML = `${lbRank(mine.rank, !metric.noMedals)}${lbAvatar(cfg.me)}<span class="lb-name">${sanitize(cfg.me)}</span>
                <span class="lb-value">${valueHTML(mine.entry)}</span><i class="bi bi-crosshair" aria-hidden="true"></i>`;
            paintUserAvatars(meBar, cfg.avatarsUrl);
        }

        // The hint is about counting models
        if (hint) hint.hidden = metric !== metrics[0];

        $id('lbSort').innerHTML = metrics.filter(m => !m.info).map(m => {
            const active = m === metric;
            const up = Boolean(m.asc) !== reversed;
            return `<button type="button" data-key="${m.key}" aria-pressed="${active}"><i class="${m.icon}" aria-hidden="true"></i> ${sanitize(m.label)}`
                 + `${active ? ` <i class="bi bi-arrow-${up ? 'up' : 'down'}" aria-hidden="true"></i>` : ''}</button>`;
        }).join('');
    }

    $id('lbSort').addEventListener('click', e => {
        const button = e.target.closest('button');
        if (!button) return;
        const key = button.dataset.key;
        reversed = key === metric.key && !reversed;
        metric = metrics.find(m => m.key === key);
        render();
        $id('lbSort').querySelector(`[data-key="${key}"]`).focus();
    });
    more.addEventListener('click', showPage);
    $id('lbAir')?.addEventListener('click', e => {
        const on = $id('leaderboard-container').classList.toggle('lb-with-air');
        e.currentTarget.setAttribute('aria-pressed', on);
        if (on) {
            watchFlown(list);
        } else {
            flownRows.disconnect();
            wanted.clear();
        }
    });
    if (cfg.mapUrl) {
        list.addEventListener('click', e => {
            const row = e.target.closest('.lb-row');
            if (row && !e.target.closest('a')) toggleMap(row);
        });
    }
    meBar.addEventListener('click', () => {
        while (!list.querySelector('.lb-mine') && shown < rows.length) showPage();
        list.querySelector('.lb-mine')?.scrollIntoView({ block: 'center' });
    });

    Promise.all([
        $.getJSON(cfg.dataUrl),
        cfg.mapUrl && Promise.resolve($.getJSON(cfg.mapUrl)).catch(() => null),
    ]).then(([response, shapes]) => {
        data = response;
        map = shapes;
        if (map) addShapes();
        Object.entries(data.flown || {}).forEach(([name, percent]) => flown.set(name, percent));
        entries = lbEntries(cfg.type, data);
        if (cfg.type === 'all') {
            $id('lbLegend').hidden = false;
            $id('lbLegend').innerHTML = [...LB_MODES, 'other'].map(mode =>
                `<span><i style="background:var(--lb-${mode})"></i>${sanitize(L[mode])}</span>`).join('');
        }
        $id('lbSearch').addEventListener('input', render);
        render();
    }, () => { list.innerHTML = lbMessage(L.error); });
}

// With `cfg.personal`, [{cc, percent, rank, todo}], one person's coverage instead of everyone's
// ranking. `todo`: travelled in, but the percentage was never worked out.
function initCoverageLeaderboard(cfg) {
    const $id = id => document.getElementById(id);
    const grid = $id('lbCountries'), detail = $id('lbDetail'), search = $id('lbSearch'), views = $id('lbView'), back = $id('lbBack');
    const nothingSelected = detail.innerHTML;
    const parentOf = cc => cc.split('-')[0];
    const bar = percent => `<div class="lb-bar${percent >= 100 ? ' lb-complete' : ''}"><span style="width:${Math.min(100, percent)}%"></span></div>`;
    const NAMES = 5;
    // `scope` is the country shown on its own, with its regions if it has some, '' for the world
    let data, map, view = 'leaders', selected = null, scope = '';
    const places = new Map();
    const inScope = () => {
        const inside = [...places.values()].filter(c => c.parent === scope);
        return inside.length || !scope ? inside : [places.get(scope)];
    };
    // A country without regions is also the only shape of its own map
    const setState = (cc, state) => (cc.includes('-') ? ['regions'] : ['countries', 'regions'])
        .forEach(source => map?.setFeatureState({ source, id: cc }, state));

    // Everything shown of a country, worked out once
    function describe({ cc, data: groups, percent, rank, todo }, regionCount) {
        const { flag, name } = processCountryCode(cc, flagPositions);
        const place = { cc, flag, regionCount, parent: cc.includes('-') ? parentOf(cc) : '', name: name || sanitize(cc) };
        if (cfg.personal) return { ...place, todo, people: 0, mine: percent || 0, known: percent !== null, myIndex: rank ? rank - 1 : -1 };
        const myIndex = groups.findIndex(group => group.usernames.includes(cfg.me));
        return {
            ...place, groups, myIndex,
            people: groups.reduce((sum, group) => sum + group.usernames.length, 0),
            mine: myIndex < 0 ? 0 : Number(groups[myIndex].percent),
            leaders: Number(groups[0].percent),
        };
    }

    const valueText = c => c.todo ? '?' : c[view] || c.known ? `${c[view]}%` : '–';

    const peopleHTML = (c, cls = '') => cfg.personal ? ''
        : `<span class="${cls}"><i class="bi bi-people" aria-hidden="true"></i> ${lbNumber(c.people)}</span>`;

    function leadersHTML(c) {
        const first = c.groups[0].usernames;
        return `<span class="lb-leader-names"><i class="bi bi-trophy" aria-hidden="true"></i> ${sanitize(first[0])}</span>${
                first.length > 1 ? `<span>+${first.length - 1}</span>` : ''}`;
    }

    function item(c) {
        const who = view === 'mine' && c.myIndex >= 0 ? lbRank(c.myIndex + 1) : cfg.personal ? '' : leadersHTML(c);
        const below = (c.todo ? `<i class="bi bi-calculator" aria-hidden="true"></i> ${sanitize(cfg.labels.todo)}` : who) + peopleHTML(c, 'lb-people');
        return `<button type="button" class="lb-country${c.todo ? ' lb-todo' : ''}" data-cc="${sanitize(c.cc)}" aria-pressed="${c.cc === selected}">
            <span class="lb-line"><span class="lb-country-name" title="${c.name}">${c.flag}<span>${c.name}</span></span>
                <span class="lb-value">${valueText(c)}</span></span>
            ${bar(c[view])}
            ${below ? `<span class="lb-leaders">${below}</span>` : ''}
        </button>`;
    }

    // By the viewer's own coverage, or else the most contested first: nearly every
    // country's leader is at 100%
    function renderList() {
        const query = search.value.trim().toLowerCase();
        const shown = inScope()
            .filter(c => c.name.toLowerCase().includes(query))
            .sort((a, b) => (b.todo || 0) - (a.todo || 0) || (view === 'mine' ? b.mine - a.mine : 0) || b.people - a.people || a.name.localeCompare(b.name));
        grid.innerHTML = shown.length ? shown.map(item).join('') : lbMessage(cfg.labels.empty);
    }

    function names(usernames) {
        const links = list => list.map(u => lbName(u, data, cfg)).join(', ');
        if (usernames.length <= NAMES) return links(usernames);
        return `${links(usernames.slice(0, NAMES))}<span hidden>, ${links(usernames.slice(NAMES))}</span>
            <button type="button" class="lb-chip">+${usernames.length - NAMES}</button>`;
    }

    const rankingHTML = c => `<ol class="lb-ranking">${c.groups.map((group, i) => `<li class="${i === c.myIndex ? 'lb-mine' : ''}">
        ${lbRank(i + 1)}<div><div>${names(group.usernames)}</div>${bar(group.percent)}</div>
        <span class="lb-value">${group.percent}%</span></li>`).join('')}</ol>`;

    const ownHTML = c => `<div class="lb-own"><strong>${valueText(c)}</strong>${c.todo ? sanitize(cfg.labels.todo) : bar(c.mine)}
        <a class="btn btn-primary" href="${cfg.detailUrl}${encodeURIComponent(c.cc)}">${sanitize(c.known ? cfg.labels.details : cfg.labels.calculate)} <i class="bi bi-arrow-right" aria-hidden="true"></i></a></div>`;

    function deselect() {
        if (selected) setState(selected, { selected: false });
        selected = null;
        grid.querySelectorAll('[aria-pressed="true"]').forEach(el => el.setAttribute('aria-pressed', false));
        detail.classList.add('lb-detail-empty');
        detail.innerHTML = nothingSelected;
        detail.querySelector('[data-countries]').hidden = Boolean(scope);
    }

    function select(cc, { fly = false, scroll = false } = {}) {
        const c = places.get(cc);
        if (!c) return;
        if (selected) setState(selected, { selected: false });
        selected = cc;
        setState(cc, { selected: true });
        if (map && fly) map.flyToPlace(cc);
        grid.querySelectorAll('.lb-country').forEach(el => el.setAttribute('aria-pressed', el.dataset.cc === cc));

        detail.classList.remove('lb-detail-empty');
        // The sprite's flags are too small for this one
        const flag = processCountryCode(cc, null, c.parent ? 'region_only' : 'auto').flag || processCountryCode(c.parent).flag;
        const country = places.get(c.parent);
        detail.innerHTML = `<header>
                <div class="lb-backdrop" aria-hidden="true">${flag}</div>
                <div class="lb-flag">${flag}</div>
                <div class="lb-place">
                    ${country ? `<small>${country.name}</small>` : ''}
                    <h2>${c.name}</h2>
                    <div class="lb-facts">
                        ${peopleHTML(c)}
                        ${c.myIndex >= 0 ? `<span>${lbRank(c.myIndex + 1)}${cfg.personal ? '' : ` <b>${c.mine}%</b>`}</span>` : ''}
                        ${!c.parent && cc !== scope ? `<a class="lb-regions" data-scope="${cc}" href="${scopeUrl(cc)}"><i class="bi bi-map" aria-hidden="true"></i> ${c.regionCount || ''} <i class="bi bi-chevron-right" aria-hidden="true"></i></a>` : ''}
                    </div>
                </div>
            </header>
            ${cfg.personal ? ownHTML(c) : rankingHTML(c)}`;
        if (scroll && window.matchMedia('(max-width: 991px)').matches) {
            detail.scrollIntoView({ block: 'start', behavior: 'smooth' });
        }
    }

    const scopeUrl = cc => cc ? `${cfg.pageUrl}?regions=true&country=${cc.toLowerCase()}` : cfg.pageUrl;

    function setScope(cc) {
        scope = inUse(cc) ? cc : '';
        const country = places.get(scope);
        deselect();
        search.value = '';
        back.hidden = !scope;
        back.innerHTML = scope
            ? `<i class="bi bi-arrow-left" aria-hidden="true"></i>${country ? `${country.flag} ${country.name}` : sanitize(scope)}` : '';
        renderList();
        map?.showScope();
        const shown = inScope();
        if (scope && shown.length === 1) select(shown[0].cc);
    }
    const inUse = cc => Boolean(cc) && [...places.values()].some(c => c.parent === cc || (c.cc === cc && !c.parent));
    const scopeInUrl = () => (new URLSearchParams(window.location.search).get('country') || '').toUpperCase();

    function goToScope(cc) {
        window.history.pushState(null, '', scopeUrl(cc));
        setScope(cc);
    }

    function setView(next) {
        view = next;
        views?.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', b.dataset.view === view));
        places.forEach(c => setState(c.cc, { percent: c[view], todo: Boolean(c.todo) }));
        renderList();
    }

    function addMap(shapes) {
        const dark = document.documentElement.getAttribute('data-bs-theme') === 'dark';
        const line = dark ? '#0d1b2a' : '#ffffff';
        const boxes = Object.fromEntries(shapes.features.map(f => [f.properties.cc, f.properties.bbox]));
        const percent = ['coalesce', ['feature-state', 'percent'], 0];
        const ramp = dark ? ['#29486a', '#3f78ad', '#86c1f3'] : ['#dcebf9', '#8fc1ea', '#2f86cf'];
        // Its own colour, as the last shade of blue looks the same at 99%
        const complete = dark ? '#3cc48a' : '#1f9d6b';
        const todo = dark ? '#8a6a24' : '#f2c866';
        const fill = ['case', ['boolean', ['feature-state', 'todo'], false], todo, ['>=', percent, 100], complete, ['>', percent, 0],
            ['interpolate', ['linear'], percent, 0, ramp[0], 50, ramp[1], 100, ramp[2]],
            dark ? '#1f3347' : '#e1e5ea'];
        const outline = ['case', ['boolean', ['feature-state', 'selected'], false], '#f08c00', line];
        const border = { 'line-color': outline, 'line-width': ['case', ['boolean', ['feature-state', 'selected'], false], 2.5, 0.6] };
        const sea = dark ? '#13263a' : '#f5f8fb';
        const round = { 'line-join': 'round', 'line-cap': 'round' };
        // Faint from afar, where the colours of the countries matter more
        const rail = {
            'line-color': dark ? '#0a1725' : '#143a5c',
            'line-opacity': ['interpolate', ['linear'], ['zoom'], 2, 0.2, 4, 0.4, 7, 1],
            'line-width': ['interpolate', ['exponential', 1.6], ['zoom'], 2, 0.4, 5, 1, 8, 3, 11, 9],
        };
        // The closer look has finer lines, and goes as close as a city state needs
        const ownRail = { ...rail, 'line-width': ['interpolate', ['linear'], ['zoom'], 4, 1, 8, 2.5, 12, 3.5] };
        const noShapes = { type: 'FeatureCollection', features: [] };
        $id('lbCoverMap').parentElement.style.setProperty('--ramp', ramp.join(','));

        // Open on the countries the viewer has been to
        const mine = [...places.values()].filter(c => (c.mine || c.todo) && boxes[c.cc]).map(c => boxes[c.cc]);
        const bounds = mine.length
            ? mine.reduce((a, b) => [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])])
            : [-125, -45, 155, 68];

        const gl = new maplibregl.Map({
            container: 'lbCoverMap',
            style: {
                version: 8,
                sources: {
                    countries: {
                        type: 'geojson', data: shapes, promoteId: 'cc',
                        attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
                    },
                    regions: { type: 'geojson', data: noShapes, promoteId: 'cc' },
                    rail: { type: 'geojson', data: new URL(cfg.railUrl, window.location.href).href },
                },
                layers: [
                    { id: 'sea', type: 'background', paint: { 'background-color': sea } },
                    { id: 'fill', type: 'fill', source: 'countries', paint: { 'fill-color': fill } },
                    { id: 'region-fill', type: 'fill', source: 'regions', filter: ['!', ['has', 'rail']], paint: { 'fill-color': fill } },
                    { id: 'rail', type: 'line', source: 'rail', layout: round, paint: rail },
                    { id: 'region-rail', type: 'line', source: 'regions', filter: ['has', 'rail'], layout: round, paint: ownRail },
                    { id: 'border', type: 'line', source: 'countries', paint: border },
                    { id: 'region-border', type: 'line', source: 'regions', filter: ['!', ['has', 'rail']], paint: border },
                ],
            },
            bounds, fitBoundsOptions: { padding: 20, maxZoom: 5 },
            maxZoom: 12, renderWorldCopies: false, dragRotate: false, pitchWithRotate: false,
            attributionControl: { compact: true },
        });
        gl.touchZoomRotate.disableRotation();
        gl.addControl(new maplibregl.NavigationControl({ showCompass: false }));
        gl.flyToPlace = cc => boxes[cc] && gl.fitBounds(boxes[cc], { padding: 50, maxZoom: scope ? 16 : 11.5 });

        // A country's regions are shown on their own, without the rest of the world
        gl.showScope = () => {
            ['fill', 'border', 'rail'].forEach(id => gl.setLayoutProperty(id, 'visibility', scope ? 'none' : 'visible'));
            gl.setPaintProperty('sea', 'background-color', scope ? line : sea);
            gl.setMaxZoom(scope ? 17 : 12);
            gl.getSource('regions').setData(noShapes);
            if (!scope) {
                gl.fitBounds(bounds, { padding: 20, maxZoom: 5 });
                return;
            }
            gl.flyToPlace(scope);
            const asked = scope;
            $.getJSON(`${cfg.regionsUrl}${asked}.json`, regions => {
                if (scope !== asked) return;
                regions.features.forEach(f => { if (f.properties.cc) boxes[f.properties.cc] = f.properties.bbox; });
                gl.getSource('regions').setData(regions);
            }).fail(() => { if (scope === asked) goToScope(''); });
        };

        const at = e => gl.queryRenderedFeatures(e.point, { layers: [scope ? 'region-fill' : 'fill'] })
            .map(f => places.get(f.properties.cc)).find(Boolean);
        const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 12, className: 'lb-popup' });
        let hovered = null;
        gl.on('click', e => {
            const c = at(e);
            if (c) select(c.cc, { fly: true });
            else deselect();
        });
        gl.on('mousemove', e => {
            const c = at(e);
            gl.getCanvas().style.cursor = c ? 'pointer' : '';
            if (c) popup.setLngLat(e.lngLat);
            if (c === hovered) return;
            hovered = c;
            if (c) popup.setHTML(`${c.flag} <b>${c.name}</b> ${valueText(c)}`).addTo(gl);
            else popup.remove();
        });
        gl.on('mouseout', () => {
            hovered = null;
            popup.remove();
        });
        gl.once('load', () => {
            map = gl;
            setView(view);
            if (scope) gl.showScope();
            if (selected) setState(selected, { selected: true });
        });
    }

    grid.addEventListener('click', e => {
        const button = e.target.closest('.lb-country');
        if (button) select(button.dataset.cc, { fly: true, scroll: true });
    });
    back.addEventListener('click', () => goToScope(''));
    window.addEventListener('popstate', () => setScope(scopeInUrl()));
    detail.addEventListener('click', e => {
        const link = e.target.closest('[data-scope]');
        if (link && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
            e.preventDefault();
            goToScope(link.dataset.scope);
            return;
        }
        const button = e.target.closest('button.lb-chip');
        if (!button) return;
        button.previousElementSibling.hidden = false;
        button.remove();
    });
    views?.addEventListener('click', e => {
        const button = e.target.closest('button');
        if (button) setView(button.dataset.view);
    });

    const noMap = () => document.querySelector('.lb-cover-map')?.remove();
    Promise.all([
        cfg.personal ? { leaderboard_data: cfg.personal } : $.getJSON(cfg.dataUrl),
        Promise.resolve($.getJSON(cfg.mapUrl)).catch(() => null),
    ]).then(([response, shapes]) => {
        data = response;
        const rows = data.leaderboard_data.map(row => ({ ...row, cc: row.cc.toUpperCase() }));
        const regionCounts = {};
        rows.filter(({ cc }) => cc.includes('-')).forEach(({ cc }) => {
            regionCounts[parentOf(cc)] = (regionCounts[parentOf(cc)] || 0) + 1;
        });
        rows.forEach(row => places.set(row.cc, describe(row, regionCounts[row.cc])));

        const ranked = [...places.values()].some(c => c.mine);
        if (views) views.hidden = !ranked;
        setView(ranked || cfg.personal ? 'mine' : 'leaders');
        setScope(scopeInUrl());
        search.addEventListener('input', renderList);
        try {
            if (shapes) addMap(shapes);
            else noMap();
        } catch (error) {
            // No WebGL: the list does without
            console.error(error);
            noMap();
        }
    }, () => {
        noMap();
        grid.innerHTML = lbMessage(cfg.labels.error);
    });
}
