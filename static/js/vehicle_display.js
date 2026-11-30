/* Shared vehicle-display helpers for air and ferry trips — the non-train counterpart
 * of wagon_img.js. Used by the public trip page and the live global map; the trips
 * table (dynamic_trips.html) keeps its own inline copy for now.
 *
 * Loading this file more than once on a page is harmless — it only (re)defines
 * idempotent window functions.
 *
 * airframeInfo(trip)
 *   Describe an air trip's aircraft as { code, label }, or null when it has none.
 *   `material_type` holds the ICAO type code itself (e.g. "B738"); the readable name
 *   comes from the `airliners` join as manufacturer + model, which is present for
 *   ~95% of logged types — the rest fall back to showing the raw code.
 *
 *   Note: do NOT reuse the "[[CODE]] Name" string built by dynamic_trips.html's
 *   renderMaterialType. That bracket form is a display-layer encoding invented there
 *   and decoded immediately after, in processHiddenData; it is never stored.
 *
 *
 * loadAirframe(code, onLoad, variant)
 *   Resolve a shape to an <img> element, or to null when no artwork exists for that
 *   type. Drawings are the airframe set (static/images/airframes/manifest.json, see
 *   src/airframes.py): gear up, gear down on hover, `variant` or the code's default.
 *   Only ~120 type codes are drawn, so a miss is the normal case, not an error — and,
 *   being answered by the manifest, it costs no request.
 *   onLoad(img) fires after the image has decoded — hook container relayout here,
 *   since the height it adds is not known until then.
 *
 * fetchAircraftPhoto(reg) / fetchVesselPhoto(endpoint, reg, at)
 *   Resolve a registration to { thumb, link, attr, country } or null; a vessel also
 *   resolves a `name`, since a ship may be logged by name, IMO or MMSI and is always
 *   shown by name — the one it carried at `at`, the trip's own date, so a crossing keeps
 *   the ship as it was rather than as it is now. Both are memoised per registration for the page's lifetime, so
 *   reopening a popup or re-toggling a leg costs nothing and a repeated vehicle is
 *   fetched once.
 *
 *   Call these only in response to a user action (opening a popup / expanding a
 *   leg), never during a bulk render: aircraft photos hit the planespotters API,
 *   and a vessel MISS makes the server run a Google Images search, download the
 *   photo and write it to disk (see get_vessel_picture in src/g_search.py).
 *
 * regCountry(reg, registrations) / loadRegistrations(url)
 *   Aircraft registration prefix → ISO country code, using static/data/registrations.json.
 *   Longest-prefix wins ("G-" before "G"). Ships carry their country in the API
 *   response instead, so they don't need this.
 *
 * photoHTML(photo)
 *   Markup for a resolved photo, reusing the global .vehiclePhotoContainer /
 *   .vehiclePhotoAttr styles from style2.css.
 */
(function () {
  function airframeInfo(trip) {
    if (!trip) return null;
    var code = (trip.material_type || '').trim();
    if (!code) return null;
    var name = [trip.manufacturer, trip.model]
      .filter(function (p) { return p; })
      .join(' ')
      .trim();
    // The drawing variant: sent as airframe_variant by the public endpoints; a
    // flight's material_type_advanced holds the same key where the raw row is given.
    var variant = trip.airframe_variant ||
      ((trip.type === 'air' || trip.type === 'helicopter' || trip.trip_type === 'air' ||
        trip.trip_type === 'helicopter') ? (trip.material_type_advanced || '') : '');
    return { code: code, label: name || code, variant: variant || null };
  }

  /* ── Airframe drawings (static/images/airframes, not in git — see src/airframes.py).
     Mostly Norebbo's; each variant names its author in `credit`. ── */
  var AIRFRAMES_BASE = '/static/images/airframes';
  var manifestPromise = null;

  function airframeManifest() {
    if (!manifestPromise) {
      // no-cache revalidates (304 when unchanged), so a rebuilt set shows up at once.
      manifestPromise = fetch(AIRFRAMES_BASE + '/manifest.json', { cache: 'no-cache' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .catch(function () { return null; });
    }
    return manifestPromise;
  }

  // Variants for a code in a loaded manifest (aliases followed), default first.
  function airframeVariants(manifest, code) {
    if (!manifest || !code) return [];
    code = String(code).trim().toUpperCase();
    code = (manifest.aliases || {})[code] || code;
    return (manifest.codes || {})[code] || [];
  }

  // -> Promise<{up, down, key, credit, variants} | null> (null: not drawn).
  function resolveAirframe(code, variant) {
    return airframeManifest().then(function (m) {
      var vs = airframeVariants(m, code);
      if (!vs.length) return null;
      var v = vs[0];
      for (var i = 0; i < vs.length; i++) if (variant && vs[i].key === variant) v = vs[i];
      var q = '.png?v=' + (m.version || 0);
      return {
        up: AIRFRAMES_BASE + '/' + v.file + '_up' + q,
        down: AIRFRAMES_BASE + '/' + v.file + '_down' + q,
        key: v.key,
        credit: v.credit || 'Norebbo',
        variants: vs
      };
    });
  }

  // Gear up by default, gear down while hovered (or tapped). Both views share one
  // frame, so the airframe stays put and only the gear appears.
  function attachGearHover(img, up, down, credit) {
    var preloaded = false;
    img.src = up;
    img.title = '© ' + (credit || 'Norebbo');
    img.dataset.gearUp = up;
    img.dataset.gearDown = down;
    img.addEventListener('mouseenter', function () {
      img.src = down;
    });
    img.addEventListener('mouseleave', function () {
      img.src = up;
    });
    img.addEventListener('load', function () {
      if (preloaded) return;
      preloaded = true;
      new Image().src = down;
    });
  }

  function loadAirframe(code, onLoad, variant) {
    if (!code) return null;
    var img = new Image();
    img.className = 'airframe';
    img.height = 50;
    var first = true;
    img.addEventListener('load', function () {
      // Only the first load: the hover swap reloads the element.
      if (first && onLoad) onLoad(img);
      first = false;
    });
    // No artwork for this type — drop the element so it never renders as a broken
    // image. Callers append eagerly and rely on this self-removal.
    img.addEventListener('error', function () {
      if (img.parentNode) img.parentNode.removeChild(img);
      if (onLoad) onLoad(null);
    });
    resolveAirframe(code, variant).then(function (r) {
      if (r) {
        attachGearHover(img, r.up, r.down, r.credit);
      } else {
        // Not drawn (or free text such as "Boeing 737-800"): nothing to request.
        if (img.parentNode) img.parentNode.removeChild(img);
        if (onLoad) onLoad(null);
      }
    });
    return img;
  }

  // Human label for a variant: plain tags as-is (engine names), '@x' through `tags`
  // (the airframeTag_x translations the page passes in).
  function airframeVariantLabel(v, tags) {
    return (v.tags || []).map(function (t) {
      return t.charAt(0) === '@' ? ((tags || {})[t.slice(1)] || t.slice(1)) : t;
    }).join(' · ');
  }

  /* ── photos ─────────────────────────────────────────────────────────────── */
  // reg -> Promise<photo|null>. Caching the PROMISE (not the result) also collapses
  // concurrent lookups of the same registration into a single request.
  var photoCache = {};

  function escAttr(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function fetchAircraftPhoto(reg) {
    if (!reg) return Promise.resolve(null);
    var key = 'air:' + reg;
    if (!photoCache[key]) {
      photoCache[key] = fetch('https://api.planespotters.net/pub/photos/reg/' + encodeURIComponent(reg))
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          var p = d && d.photos && d.photos[0];
          if (!p) return null;
          return {
            thumb: p.thumbnail_large && p.thumbnail_large.src,
            link: p.link,
            attr: '©' + (p.photographer || '') + '/planespotters.net',
            country: ''
          };
        })
        // A third-party outage must not break the rest of the panel.
        .catch(function () { return null; });
    }
    return photoCache[key];
  }

  function fetchVesselPhoto(endpoint, reg, at) {
    if (!reg) return Promise.resolve(null);
    // `at` is part of the key: one ship answers with different names on different dates
    // once it has been renamed, so two trips on the same hull are two lookups.
    var key = 'ship:' + reg + '@' + (at || '');
    if (!photoCache[key]) {
      photoCache[key] = fetch(endpoint + '?vesselName=' + encodeURIComponent(reg)
                              + (at ? '&at=' + encodeURIComponent(at) : ''))
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          // The endpoint answers `null` when it finds nothing — guard the shape
          // before reading it, which is what makes the trips table throw today.
          if (!d || !d.image) return null;
          return {
            thumb: d.image,
            link: d.link || '',
            // The credit comes with the photo now that they arrive from more than one
            // place: vesselfinder, Wikimedia Commons (whose licence requires naming the
            // author) or an admin's own upload, which needs none.
            attr: d.attribution || '',
            country: d.country || '',
            // The ship's name, whichever of name/IMO/MMSI was searched for. Empty
            // when no name is on record; callers keep showing what was typed.
            name: d.name || ''
          };
        })
        .catch(function () { return null; });
    }
    return photoCache[key];
  }

  var registrationsPromise = null;
  function loadRegistrations(url) {
    if (!registrationsPromise) {
      registrationsPromise = fetch(url)
        .then(function (r) { return r.ok ? r.json() : {}; })
        .catch(function () { return {}; });
    }
    return registrationsPromise;
  }

  function regCountry(reg, registrations) {
    if (!reg || !registrations) return '';
    for (var i = reg.length; i > 0; i--) {
      var candidate = reg.slice(0, i);
      if (candidate in registrations) return registrations[candidate].iso;
    }
    return '';
  }

  function photoHTML(photo) {
    if (!photo || !photo.thumb) return '';
    // A photo may need a credit without having a page to link to, and an admin's own
    // upload needs none at all — so the credit hangs off the text, not the link.
    var credit = '';
    if (photo.attr) {
      credit = photo.link
        ? '<a href="' + escAttr(photo.link) + '" target="_blank" rel="noopener" class="vehiclePhotoAttr">' + escAttr(photo.attr) + '</a>'
        : '<span class="vehiclePhotoAttr">' + escAttr(photo.attr) + '</span>';
    }
    return '<div class="vehiclePhotoContainer"><img src="' + escAttr(photo.thumb) + '" alt="">' + credit + '</div>';
  }

  window.airframeInfo    = airframeInfo;
  window.loadAirframe    = loadAirframe;
  window.airframeManifest = airframeManifest;
  window.airframeVariants = airframeVariants;
  window.resolveAirframe  = resolveAirframe;
  window.attachGearHover  = attachGearHover;
  window.airframeVariantLabel = airframeVariantLabel;
  window.fetchAircraftPhoto = fetchAircraftPhoto;
  window.fetchVesselPhoto   = fetchVesselPhoto;
  window.loadRegistrations  = loadRegistrations;
  window.regCountry         = regCountry;
  window.photoHTML          = photoHTML;
})();
