/* /login and /admin. What's on these pages comes from the API, which checks the session. */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  function show(el, on) { el.hidden = !on; }
  function h(tag, attrs) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      var value = attrs[key];
      if (key === "class") { node.className = value; }
      else if (key === "text") { node.textContent = value; }
      else if (key.indexOf("on") === 0) { node.addEventListener(key.slice(2), value); }
      else if (value !== false && value !== null && value !== undefined) { node.setAttribute(key, value === true ? "" : value); }
    });
    Array.prototype.slice.call(arguments, 2).forEach(function (child) { if (child) { node.appendChild(child); } });
    return node;
  }

  // ---- /login

  if ($("login-form")) {
    var setting = /^\/login\/set\/([^/]+)$/.exec(window.location.pathname);
    var fail = function (code) {
      var messages = {
        wrong_password: "That email and password don't match.",
        slow_down: "Too many tries. Wait a few minutes.",
        password_too_short: "Use at least 12 characters.",
        link_used: "This link has been used or has expired. Ask an owner for a new one."
      };
      $("login-error").textContent = messages[code] || "That didn't work. Try again.";
      show($("login-error"), true);
    };
    if (setting) {
      document.querySelector(".gate h2").textContent = "Set your password";
      document.querySelector(".gate .muted").textContent = "At least 12 characters. This link works once.";
      show($("email-field"), false);
      $("password-label").textContent = "New password";
      $("password").autocomplete = "new-password";
      $("login-button").textContent = "Set password and sign in";
      $("password").focus();
    }
    $("login-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var send = setting
        ? fetch(window.location.pathname, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: $("password").value }) })
        : fetch("/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ email: $("email").value, password: $("password").value }) });
      send.then(function (res) {
        if (res.ok) { window.location.href = "/admin"; return; }
        return res.json().catch(function () { return {}; }).then(function (d) { fail(d.error); });
      }).catch(function () { fail(""); });
    });
    return;
  }

  // ---- /admin

  var MESSAGES = {
    invalid_destination: "Check the server: it has to start rtmp:// or rtmps://. A platform that's turned on needs a server and a key.",
    invalid_input: "Check what you entered and try again.",
    platform_not_connected: "Connect that platform's account under Platform accounts first, or use a stream key.",
    app_not_set: "Enter the app's client ID and secret and save them first.",
    file_type_not_allowed: "Use a PNG.",
    file_too_large: "That file is over 2 MB.",
    on_air: "It's live now. End it in the room first.",
    recording_in_progress: "It's still recording. Stop the recording first.",
    recordings_choice_needed: "Choose whether to keep its recordings.",
    bucket_unavailable: "The recordings couldn't be deleted from the bucket, so nothing was deleted. Try again, or keep the recordings."
  };

  function api(path, method, body, raw) {
    var options = { method: method || "GET" };
    if (raw) { options.body = raw; }
    else if (body !== undefined) { options.headers = { "Content-Type": "application/json" }; options.body = JSON.stringify(body); }
    return fetch("/admin/api" + path, options).then(function (res) {
      if (res.status === 401) { window.location.href = "/login"; throw new Error("signed out"); }
      return res.json().catch(function () { return {}; }).then(function (d) {
        if (!res.ok) { var err = new Error(d.error); err.code = d.error; throw err; }
        return d;
      });
    });
  }
  function fail(err) {
    if (err.message === "signed out") { return; }
    $("admin-error").textContent = MESSAGES[err.code] || "That didn't save. Try again.";
    show($("admin-error"), true);
    show($("admin-saved"), false);
  }
  function saved(text) {
    show($("admin-error"), false);
    $("admin-saved").textContent = text;
    show($("admin-saved"), true);
    // Often pressed far down the page: bring the answer into view.
    $("admin-saved").scrollIntoView({ block: "nearest" });
  }

  function go(page) {
    ["sessions", "session", "brand", "keys", "platforms", "accounts", "activity", "me"].forEach(function (name) { show($("page-" + name), name === page); });
    document.querySelectorAll("[data-page]").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.page === page || (page === "session" && b.dataset.page === "sessions"))); });
    show($("admin-error"), false);
    show($("admin-saved"), false);
  }

  var publicUrl = "";
  var allRooms = [];
  var view = { q: "", filter: "all", sort: "smart", olderShown: false };
  try { var kept = JSON.parse(sessionStorage.getItem("live-sessions-view") || "{}"); view.filter = kept.filter || "all"; view.sort = kept.sort || "smart"; view.q = kept.q || ""; } catch (e) { /* a private window: start fresh */ }
  function keepView() { try { sessionStorage.setItem("live-sessions-view", JSON.stringify({ q: view.q, filter: view.filter, sort: view.sort })); } catch (e) { /* nothing to keep it in */ } }

  var HOUR = 36e5, DAY = 24 * HOUR;
  // Live, coming up, or behind us. A session that never went live and is hours past its time is behind us too.
  // A session still marked live long after it was due almost certainly never got ended.
  function leftOpen(r) { return r.phase === "live" && Date.parse(r.startsAt) < Date.now() - 12 * HOUR; }
  function bucket(r) {
    if (leftOpen(r)) { return "past"; }
    if (r.phase === "live") { return "live"; }
    if (r.phase === "ended") { return "past"; }
    return Date.parse(r.startsAt) < Date.now() - 6 * HOUR ? "past" : "upcoming";
  }
  function relative(ms) {
    var mins = Math.max(1, Math.round(ms / 6e4));
    if (mins < 60) { return mins + (mins === 1 ? " minute" : " minutes"); }
    var hours = Math.round(ms / HOUR);
    if (hours < 48) { return hours + (hours === 1 ? " hour" : " hours"); }
    return Math.round(ms / DAY) + " days";
  }
  function statusTag(r) {
    var b = bucket(r), diff = Date.parse(r.startsAt) - Date.now();
    if (leftOpen(r)) { return h("span", { class: "tag warn", title: "It was started and never ended, and it's well past its time. Open it and end it in the room.", text: "Left open: end it" }); }
    if (b === "live") { return h("span", { class: "tag live", text: "Live now" }); }
    if (r.phase === "ended") { return h("span", { class: "tag quiet", text: "Ended" }); }
    if (b === "past") { return h("span", { class: "tag quiet", text: "Never went live" }); }
    if (diff <= 0) { return h("span", { class: "tag due", text: "Due now" }); }
    return h("span", { class: "tag", text: "In " + relative(diff) });
  }
  function crewTag(r) {
    if (!r.crew || bucket(r) === "past") { return null; }
    if (!r.crew.host) { return h("span", { class: "tag warn", title: "Nobody has a host link for this session yet.", text: "No host yet" }); }
    var total = r.crew.host + r.crew.producer + r.crew.guest;
    return h("span", { class: "tag quiet", title: r.crew.host + " host, " + r.crew.producer + " producer, " + r.crew.guest + " guest", text: total + (total === 1 ? " person" : " people") });
  }
  function dateBlock(r) {
    var d = new Date(r.startsAt), year = d.getFullYear() === new Date().getFullYear() ? "" : d.getFullYear() + " · ";
    return h("span", { class: "sdate" },
      h("b", { text: d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) }),
      h("small", { text: year + d.toLocaleDateString(undefined, { weekday: "short" }) + " · " + d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) }));
  }
  function addressOf(r) { return publicUrl.replace(/^https?:\/\//, "") + "/" + r.slug; }

  function sessionRow(r) {
    return h("li", {}, h("button", { class: "srow " + bucket(r), type: "button", "data-room": r.id, onclick: function () { session(r.id); } },
      dateBlock(r),
      h("span", { class: "smain" }, h("strong", { text: r.title }), h("span", { text: addressOf(r) })),
      h("span", { class: "sside" }, statusTag(r), crewTag(r))));
  }

  var BUCKETS = [["live", "Live now"], ["upcoming", "Upcoming"], ["past", "Past"]];
  var SORTS = { smart: "Live, then upcoming, then past", newest: "Newest first", oldest: "Oldest first", title: "Title, A to Z" };
  var SORT_FN = {
    smart: function (a, b) { var ba = bucket(a), bb = bucket(b); if (ba !== bb) { return BUCKETS.map(function (x) { return x[0]; }).indexOf(ba) - BUCKETS.map(function (x) { return x[0]; }).indexOf(bb); } return ba === "past" ? Date.parse(b.startsAt) - Date.parse(a.startsAt) : Date.parse(a.startsAt) - Date.parse(b.startsAt); },
    newest: function (a, b) { return Date.parse(b.startsAt) - Date.parse(a.startsAt); },
    oldest: function (a, b) { return Date.parse(a.startsAt) - Date.parse(b.startsAt); },
    title: function (a, b) { return a.title.localeCompare(b.title); }
  };

  function paintSessions() {
    var q = view.q.trim().toLowerCase();
    var matched = allRooms.filter(function (r) { return !q || (r.title + " " + r.slug).toLowerCase().indexOf(q) >= 0; });
    var counts = { all: matched.length, live: 0, upcoming: 0, past: 0 };
    matched.forEach(function (r) { counts[bucket(r)] += 1; });
    document.querySelectorAll("[data-filter]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.filter === view.filter));
      b.querySelector(".n").textContent = counts[b.dataset.filter];
    });
    var shown = matched.filter(function (r) { return view.filter === "all" || bucket(r) === view.filter; }).sort(SORT_FN[view.sort]);
    $("s-count").textContent = shown.length === allRooms.length ? allRooms.length + (allRooms.length === 1 ? " session" : " sessions") : shown.length + " of " + allRooms.length;
    var out = $("s-results");
    out.textContent = "";
    if (!allRooms.length) {
      out.appendChild(h("p", { class: "muted", text: "None yet. Sessions come from the VisionCast studio, when you create a room on a session's Hosting page." }));
      return;
    }
    if (!shown.length) {
      out.appendChild(h("div", { class: "empty" }, h("p", { text: q ? "Nothing matches “" + view.q.trim() + "”." : "No " + view.filter + " sessions." }),
        h("button", { class: "mini", type: "button", text: "Show all sessions", onclick: function () { view.q = ""; view.filter = "all"; $("s-search").value = ""; keepView(); paintSessions(); } })));
      return;
    }
    if (view.sort !== "smart") {
      var flat = h("ul", { class: "slist" });
      shown.forEach(function (r) { flat.appendChild(sessionRow(r)); });
      out.appendChild(flat);
      return;
    }
    BUCKETS.forEach(function (pair) {
      var items = shown.filter(function (r) { return bucket(r) === pair[0]; });
      if (!items.length) { return; }
      // Past sessions pile up: keep the latest in view, and the rest a press away unless someone is looking for one.
      var cut = pair[0] === "past" && !q && view.filter !== "past" && !view.olderShown && items.length > 6;
      var list = h("ul", { class: "slist" });
      (cut ? items.slice(0, 6) : items).forEach(function (r) { list.appendChild(sessionRow(r)); });
      var group = h("section", { class: "sgroup " + pair[0], "aria-label": pair[1] },
        h("h3", {}, document.createTextNode(pair[1]), h("span", { class: "n", text: String(items.length) })), list);
      if (cut) {
        group.appendChild(h("button", { class: "mini more", type: "button", text: "Show " + (items.length - 6) + " older " + (items.length - 6 === 1 ? "session" : "sessions"), onclick: function () { view.olderShown = true; paintSessions(); } }));
      }
      out.appendChild(group);
    });
  }

  function sessions() {
    go("sessions");
    api("/rooms").then(function (d) {
      publicUrl = d.publicUrl;
      allRooms = d.rooms;
      view.olderShown = false;
      var page = $("page-sessions");
      page.textContent = "";
      page.appendChild(h("h2", { text: "Sessions" }));
      if (!allRooms.length) {
        page.appendChild(h("div", { id: "s-results" }));
        page.appendChild(h("span", { id: "s-count", hidden: true }));
        paintSessions();
        return;
      }
      var search = h("input", { id: "s-search", type: "search", class: "search", placeholder: "Search by title or address", autocomplete: "off", "aria-label": "Search sessions", value: view.q });
      search.addEventListener("input", function () { view.q = search.value; keepView(); paintSessions(); });
      search.addEventListener("keydown", function (event) { if (event.key === "Escape" && search.value) { search.value = ""; view.q = ""; keepView(); paintSessions(); } });
      var chips = h("div", { class: "chips", role: "group", "aria-label": "Show" });
      [["all", "All"], ["live", "Live"], ["upcoming", "Upcoming"], ["past", "Past"]].forEach(function (pair) {
        chips.appendChild(h("button", { class: "seg", type: "button", "data-filter": pair[0], onclick: function () { view.filter = pair[0]; keepView(); paintSessions(); } }, document.createTextNode(pair[1]), h("span", { class: "n" })));
      });
      var sort = h("select", { id: "s-sort", "aria-label": "Sort sessions" });
      Object.keys(SORTS).forEach(function (key) { sort.appendChild(h("option", { value: key, text: SORTS[key], selected: key === view.sort })); });
      sort.addEventListener("change", function () { view.sort = sort.value; keepView(); paintSessions(); });
      page.appendChild(h("div", { class: "stools" }, search, chips, sort, h("span", { id: "s-count", class: "muted small", role: "status" })));
      page.appendChild(h("div", { id: "s-results" }));
      paintSessions();
    }).catch(fail);
  }

  function copyable(label, value) {
    var field = h("code", { text: value });
    return h("div", { class: "file" }, h("div", {}, h("strong", { text: label }), h("div", {}, field)),
      h("div", { class: "acts" }, h("button", { class: "mini", type: "button", text: "Copy", onclick: function () { navigator.clipboard.writeText(value); saved(label + " copied."); } })));
  }

  function jumpTo(id) {
    var el = $(id);
    if (el) { el.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" }); }
  }

  function session(id) {
    go("session");
    window.location.hash = id;
    api("/rooms/" + encodeURIComponent(id)).then(function (d) {
      var page = $("page-session");
      page.textContent = "";
      page.appendChild(h("button", { class: "mini", type: "button", text: "← All sessions", onclick: function () { window.location.hash = ""; sessions(); } }));
      var when = new Date(d.startsAt);
      page.appendChild(h("div", { class: "shead" }, h("h2", { text: d.title }), statusTag(d)));
      page.appendChild(h("p", { class: "muted small shead-when", text: when.toLocaleString(undefined, { weekday: "long", month: "long", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" }) }));

      var phaseText = { not_live: "Not live yet", live: "Live now", ended: "Ended" }[d.phase] || d.phase;
      var status = h("div", { class: "box admin-box", id: "session-phase" }, h("h3", { text: "Status" }),
        h("div", { class: "file" }, h("strong", { text: phaseText }),
          allRooms.some(function (x) { return x.id === id && leftOpen(x); }) ? h("span", { class: "muted small", text: "Started long ago and never ended. Open the room and press End to close it." }) : null,
          d.phase === "ended" ? h("button", { class: "mini", type: "button", text: "Reopen session", title: "Opens it again, not live. Attendees go back to the countdown.", onclick: function () {
            api("/rooms/" + encodeURIComponent(id) + "/reopen", "POST").then(function () { session(id); saved("Reopened. You can go live again from the room."); }).catch(fail);
          } }) : null));
      var links = h("div", { class: "box admin-box", id: "links-box" }, h("h3", { text: "Where it lives" }),
        h("div", { class: "file" }, h("div", {}, h("strong", { text: "Attendees" }), h("div", {}, h("code", { text: publicUrl + "/" + d.slug }))), h("span", { class: "muted small", text: "Each registrant comes in on their own link, from the waiting room." })),
        h("div", { class: "file" }, h("div", {}, h("strong", { text: "Crew" }), h("div", {}, h("code", { text: publicUrl + "/" + d.slug + "/green-room" }))), h("span", { class: "muted small", text: "Opened with one of the links below." })));
      var crew = crewBox(id, d.crew);

      var form = h("form", {});
      d.destinations.forEach(function (row) {
        var on = h("input", { type: "checkbox", name: row.platform + "-armed", checked: row.armed });
        var server = h("input", { name: row.platform + "-server", value: row.server, placeholder: "rtmps://", spellcheck: "false" });
        var key = h("input", { type: "password", autocomplete: "off", name: row.platform + "-key", placeholder: row.key === "none" ? "Stream key" : "Leave empty to keep it" });
        var label = { own: "Set for this session", saved: "Using your saved key", none: "Not set" }[row.key];
        var fields = h("div", { class: "dest-fields" }, h("p", { class: "muted small", text: row.help }),
          h("label", { text: "Server" }), server,
          h("label", {}, document.createTextNode("Stream key "), h("span", { class: "muted small", text: "(" + label + ")" })), key,
          row.error ? h("p", { class: "error small", text: row.error }) : null);
        show(fields, row.armed);
        on.addEventListener("change", function () { show(fields, on.checked); });
        form.appendChild(h("div", { class: "dest", "data-dest": row.platform },
          h("label", { class: "check" }, on, document.createTextNode(" " + row.label)), fields));
      });
      form.appendChild(h("button", { class: "btn btn-primary-inline", type: "submit", text: "Save broadcast settings" }));
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        var rows = d.destinations.map(function (row) {
          return { platform: row.platform, armed: form.elements[row.platform + "-armed"].checked, server: form.elements[row.platform + "-server"].value.trim(), key: form.elements[row.platform + "-key"].value.trim() };
        });
        api("/rooms/" + encodeURIComponent(id) + "/destinations", "PUT", { destinations: rows }).then(function () { session(id); saved("Saved. Turned-on platforms start when you go live."); }).catch(fail);
      });
      var broadcast = h("div", { class: "box admin-box", id: "broadcast-box" }, h("h3", { text: "Broadcast to other platforms" }),
        h("p", { class: "muted small", text: "Turned-on platforms start when you go live, from one encode. A platform that fails doesn't affect the others or your audience. Hosts and producers see each one's status in the room's Broadcast tab." }), form);

      var recordings = recordingsBox(id, d);
      var remove = deleteBox(id, d);

      // What someone opens this page for depends on where the session is: before it, the crew; after it, the recording.
      var order = d.phase === "ended"
        ? [["Recordings", recordings], ["Crew", crew], ["Links", links], ["Broadcast", broadcast], ["Delete", remove]]
        : [["Links", links], ["Crew", crew], ["Broadcast", broadcast], ["Recordings", recordings], ["Delete", remove]];
      var jump = h("nav", { class: "jump", "aria-label": "On this page" });
      order.forEach(function (pair) { jump.appendChild(h("button", { class: "seg", type: "button", text: pair[0], onclick: function () { jumpTo(pair[1].id); } })); });
      page.appendChild(jump);
      // The tag by the title says where it is; this is here for the one thing to do about it.
      if (d.phase === "ended") { page.appendChild(status); }
      order.forEach(function (pair) { page.appendChild(pair[1]); });
    }).catch(function (err) { sessions(); fail(err); });
  }

  function deleteBox(id, d) {
    var box = h("div", { class: "box admin-box", id: "delete-session" }, h("h3", { text: "Delete this session" }),
      h("p", { class: "muted small", text: "Its attendee and crew links stop working, and anyone still in it is put out. If it's linked to an event in VisionCast, the event is unlinked from it within a few minutes; the event and its registrations stay, and you can link it to a new room." }));
    if (d.phase === "live") {
      box.appendChild(h("p", { class: "small", text: "It's live now. End it in the room first." }));
      return box;
    }
    var count = d.recordings.length + d.local.filter(function (f) { return f.inBucket; }).length;
    var keep = null;
    if (count) {
      keep = h("input", { type: "radio", name: "delete-recordings", value: "keep", checked: true });
      var drop = h("input", { type: "radio", name: "delete-recordings", value: "delete" });
      box.appendChild(h("fieldset", { class: "delete-choice" },
        h("legend", { class: "small", text: count === 1 ? "It has 1 recording." : "It has " + count + " recordings." }),
        h("label", { class: "check" }, keep, document.createTextNode(" Keep the files in the bucket, under recordings/" + id + "/")),
        h("label", { class: "check" }, drop, document.createTextNode(" Delete them too. This can't be undone."))));
    }
    box.appendChild(armed("Delete session", function () {
      var body = keep ? { recordings: keep.checked ? "keep" : "delete" } : {};
      api("/rooms/" + encodeURIComponent(id), "DELETE", body).then(function (r) {
        window.location.hash = "";
        sessions();
        saved("Deleted " + d.title + "." + (r.filesDeleted ? " " + r.filesDeleted + (r.filesDeleted === 1 ? " file" : " files") + " removed from the bucket." : ""));
      }).catch(fail);
    }, "danger"));
    return box;
  }

  function megabytes(bytes) { return bytes >= 1e9 ? (bytes / 1e9).toFixed(1) + " GB" : Math.max(1, Math.round(bytes / 1e6)) + " MB"; }
  function link(href, text, download) {
    return h("a", { class: "mini", href: download ? href + (href.indexOf("?") < 0 ? "?" : "&") + "download=1" : href, rel: "noopener noreferrer", target: "_blank", text: text });
  }

  // Recordings live in the bucket, speakers' own copies on this server. Links work for a few hours.
  function recordingsBox(id, d) {
    var box = h("div", { class: "box admin-box", id: "recordings" }, h("h3", { text: "Recordings and captions" }),
      h("p", { class: "muted small", text: "Play or download them here. Links work for a few hours: open this page again for new ones. Publish one to give it a page anyone with the link can watch, which VisionCast can use as the session's recording." }));
    if (!d.recordings.length && !(d.local || []).length) { box.appendChild(h("p", { class: "muted small", text: "Nothing recorded yet." })); }
    d.recordings.forEach(function (r) {
      var name = (r.filename || "").split("/").pop() || "Recording";
      var done = r.status === "complete" && r.downloadUrl;
      var meta = done ? Math.max(1, Math.round(r.durationSeconds / 60)) + " min · " + megabytes(r.sizeBytes) : (r.error ? "Failed: " + r.error : r.status);
      var actions = h("span", { class: "row" });
      if (done) {
        actions.appendChild(link(r.downloadUrl, "Play"));
        actions.appendChild(link(r.downloadUrl, "Download", true));
        actions.appendChild(r.watchUrl
          ? armed("Unpublish", function () { api("/rooms/" + encodeURIComponent(id) + "/recordings/" + encodeURIComponent(r.egressId) + "/unpublish", "POST").then(function () { session(id); saved("Unpublished. Its page no longer works."); }).catch(fail); }, "danger")
          : h("button", { class: "mini", type: "button", text: "Publish", onclick: function () {
            api("/rooms/" + encodeURIComponent(id) + "/recordings/" + encodeURIComponent(r.egressId) + "/publish", "POST").then(function () { session(id); saved("Published. Anyone with the link can watch it."); }).catch(fail);
          } }));
      }
      box.appendChild(h("div", { class: "file", "data-recording": r.egressId },
        h("div", {}, h("strong", { text: name }), h("div", { class: "muted small", text: meta }),
          r.watchUrl ? h("div", { class: "small" }, document.createTextNode("Published: "), h("a", { href: r.watchUrl, rel: "noopener noreferrer", target: "_blank", text: r.watchUrl })) : null),
        actions));
      r.captions.forEach(function (f) {
        var label = f.speaker + " · " + (f.kind === "srt" ? "SRT" : "transcript");
        box.appendChild(h("div", { class: "file small" }, h("span", { text: label }), f.url ? h("span", { class: "row" }, link(f.url, "Open"), link(f.url, "Download", true)) : h("span", { class: "muted", text: f.filename })));
      });
    });
    if ((d.local || []).length) {
      box.appendChild(h("h3", { text: "Speakers' own recordings" }));
      box.appendChild(h("p", { class: "muted small", text: "Each speaker's camera and microphone, recorded in their browser at full quality. Kept on this server." }));
      d.local.forEach(function (f) {
        box.appendChild(h("div", { class: "file", "data-local": f.id },
          h("div", {}, h("strong", { text: f.name }), h("div", { class: "muted small", text: megabytes(f.sizeBytes) + (f.finished ? "" : " · still uploading or cut short") })),
          h("span", { class: "row" }, link(f.url, "Play"), link(f.url, "Download", true))));
      });
    }
    return box;
  }

  // For what can't be undone: the first press asks, the second does it.
  function armed(label, fn, cls) {
    var armedUntil = 0;
    var button = h("button", { class: "mini" + (cls ? " " + cls : ""), type: "button", text: label, onclick: function () {
      if (Date.now() < armedUntil) { armedUntil = 0; button.textContent = label; fn(); return; }
      armedUntil = Date.now() + 4000;
      button.textContent = "Click again to confirm";
      setTimeout(function () { button.textContent = label; }, 4000);
    } });
    return button;
  }

  var myEmail = "";
  var mine = {};
  var ROLE_HELP = { host: "On stage, runs the show", producer: "Runs the show, never seen or heard", guest: "Comes on stage when brought on" };
  var ROLE_LONG = {
    host: "Goes on stage and runs the show. Can go live, end the session and bring people on and off stage.",
    producer: "Runs the show from behind the scenes: moves people on and off stage and can go live. Never seen or heard by the audience.",
    guest: "Waits in the green room and comes on stage when a host or producer brings them on."
  };
  var ROLE_ORDER = { host: 0, producer: 1, guest: 2 };

  function field(text, control, help) {
    var label = h("label", { for: control.id, text: text });
    return h("div", { class: "field" }, label, control, help ? h("p", { class: "muted small", text: help }) : null);
  }

  function isMe(m) { return !!m.email && m.email.toLowerCase() === myEmail.toLowerCase(); }
  function badge(role) { return h("span", { class: "badge " + role, text: role }); }
  function youTag() { return h("span", { class: "tag you", text: "You" }); }

  // Who needs a link, in the words people ask it in. Open while a session has no crew, since that's when someone is wondering.
  function whoNeedsWhat(open) {
    return h("details", { class: "who-help", open: open },
      h("summary", { text: "Who needs a link?" }),
      h("dl", {},
        h("dt", { text: "Attendees" }), h("dd", { text: "Nothing to set up. They register in VisionCast and come in through its waiting room." }),
        h("dt", { text: "Hosts, producers, guests" }), h("dd", { text: "One personal link each, made here. A guest has no controls; they come on stage when a host or producer brings them on." }),
        h("dt", { text: "You" }), h("dd", { text: "Signing in here is for settings. It doesn't put you in the room. To be in it, add yourself as a host or producer, or open the room from this session's Hosting page in VisionCast, which gives you your own host link." })));
  }

  function addMe(room, role) {
    return h("button", { class: "mini primary", type: "button", "data-add-me": role, text: "Add me as " + role, onclick: function () {
      api("/rooms/" + encodeURIComponent(room) + "/crew", "POST", { name: mine.name || myEmail.split("@")[0], email: myEmail, role: role, key: "account-" + mine.id }).then(function () {
        session(room);
        saved("You're in as " + role + ". Use Join room to open it.");
      }).catch(fail);
    } });
  }

  function crewActions(room, m, refresh) {
    return h("div", { class: "acts" },
      isMe(m) ? h("a", { class: "mini primary", href: m.url, target: "_blank", rel: "noopener noreferrer", text: "Join room" }) : null,
      h("button", { class: "mini", type: "button", text: "Copy link", onclick: function () { navigator.clipboard.writeText(m.url).then(function () { saved("Link for " + m.name + " copied."); }, function () { saved(m.url); }); } }),
      armed("New link", function () {
        api("/rooms/" + encodeURIComponent(room) + "/crew/" + m.id + "/new-link", "POST").then(function () { refresh(); saved("The old link for " + m.name + " no longer works, and they've been put out of the room."); }).catch(fail);
      }),
      armed("Remove", function () {
        api("/rooms/" + encodeURIComponent(room) + "/crew/" + m.id, "DELETE").then(function () { refresh(); saved(m.name + " has been removed."); }).catch(fail);
      }, "danger"));
  }

  function crewRow(room, m, refresh, detail) {
    return h("div", { class: "file", "data-member": m.name },
      h("div", {}, h("strong", { text: m.name }), document.createTextNode(" "), badge(m.role), isMe(m) ? document.createTextNode(" ") : null, isMe(m) ? youTag() : null,
        detail ? h("div", { class: "muted small", text: detail }) : null),
      crewActions(room, m, refresh));
  }

  function crewBox(room, crew) {
    var box = h("div", { class: "box admin-box", id: "crew-box" }, h("h3", { text: "Crew" }),
      h("p", { class: "muted small", text: "Everyone gets their own link. Anyone with a link can act as that person, so send it only to them. You can replace or remove one without touching anyone else's." }),
      whoNeedsWhat(!crew.length));
    if (!crew.some(isMe)) {
      box.appendChild(h("div", { class: "you-strip" },
        h("div", {}, h("strong", { text: "You're not in this session's crew." }), h("p", { class: "muted small", text: "Add yourself to go on stage or run the show. It makes a link just for you." })),
        h("div", { class: "row" }, addMe(room, "host"), addMe(room, "producer"))));
    }
    if (!crew.length) { box.appendChild(h("p", { class: "muted small", text: "Nobody yet." })); }
    crew.slice().sort(function (a, b) { return ROLE_ORDER[a.role] - ROLE_ORDER[b.role]; }).forEach(function (m) {
      box.appendChild(crewRow(room, m, function () { session(room); }, [m.title, m.email].filter(Boolean).join(" · ")));
    });
    var name = h("input", { id: "crew-name", maxlength: "80", required: true });
    var title = h("input", { id: "crew-title", maxlength: "80" });
    var role = h("select", { id: "crew-role" });
    Object.keys(ROLE_HELP).forEach(function (r) { role.appendChild(h("option", { value: r, text: r.charAt(0).toUpperCase() + r.slice(1) })); });
    var roleHelp = h("p", { class: "muted small", text: ROLE_LONG[role.value] });
    role.addEventListener("change", function () { roleHelp.textContent = ROLE_LONG[role.value]; });
    var form = h("form", { id: "crew-form", class: "admin-form" }, h("h4", { text: "Add a host, producer or guest" }),
      h("div", { class: "field" }, h("label", { for: "crew-role", text: "Role" }), role, roleHelp),
      field("Name", name), field("Title (optional)", title, "Shown on stage."), h("button", { class: "btn btn-primary-inline", type: "submit", text: "Add" }));
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      api("/rooms/" + encodeURIComponent(room) + "/crew", "POST", { name: name.value, title: title.value, role: role.value }).then(function () { session(room); saved("Added. Copy their link and send it to them."); }).catch(fail);
    });
    box.appendChild(form);
    return box;
  }

  var PEOPLE_ROLES = [
    ["owner", "Owner", "Signs in here. Manages sessions and settings, and adds people."],
    ["admin", "Admin", "Signs in here. Manages sessions and settings."],
    ["host", "Host", ROLE_LONG.host],
    ["producer", "Producer", ROLE_LONG.producer],
    ["guest", "Guest", ROLE_LONG.guest]
  ];

  function accountRow(a, addSelf) {
    var you = a.email === myEmail;
    return h("div", { class: "file", "data-account": a.email },
      h("div", {}, h("strong", { text: a.email }), document.createTextNode(" "), h("span", { class: "badge " + (a.role === "owner" ? "host" : "guest"), text: a.role }), you ? document.createTextNode(" ") : null, you ? youTag() : null,
        h("div", { class: "muted small", text: (a.hasPassword ? "" : "No password yet. ") + (a.lastLoginAt ? "Last signed in " + new Date(a.lastLoginAt).toLocaleString() : "Hasn't signed in yet") })),
      h("div", { class: "acts" },
        // Signed in here is not the same as being in a room: this is the way across.
        you ? h("button", { class: "mini", type: "button", "data-add-self": "1", text: "Add me to a session", title: "Make a host or producer link for you", onclick: addSelf }) : null,
        // Your own password is changed under Your account: this would sign you out and lose the link.
        you ? null : armed("Reset password", function () {
          api("/accounts/" + a.id + "/reset", "POST").then(function (r) { accounts(); showLink(a.email, r.setPasswordUrl); }).catch(fail);
        }),
        you ? null : armed("Remove", function () {
          api("/accounts/" + a.id, "DELETE").then(function () { accounts(); saved(a.email + " has been removed and signed out."); }).catch(function (err) {
            if (err.code === "last_owner") { $("admin-error").textContent = "There has to be at least one owner."; show($("admin-error"), true); } else { fail(err); }
          });
        }, "danger")));
  }

  function roleLegend() {
    var rows = [
      ["owner", "Signs in", "Everything, including adding people."],
      ["admin", "Signs in", "Sessions, brand and stream keys."],
      ["host", "Link to one session", "Goes on stage and runs the show."],
      ["producer", "Link to one session", "Runs the show, never seen or heard."],
      ["guest", "Link to one session", "Comes on stage when brought on."],
      ["attendee", "Nothing to set up", "Registers in VisionCast and watches."]
    ];
    var list = h("div", { class: "legend", role: "list" });
    rows.forEach(function (r) {
      list.appendChild(h("div", { class: "legend-row", role: "listitem" }, badge(r[0]), h("span", { class: "legend-how", text: r[1] }), h("span", { class: "muted small", text: r[2] })));
    });
    return list;
  }

  function accounts() {
    go("accounts");
    Promise.all([api("/accounts"), api("/rooms")]).then(function (results) {
      var d = results[0], rooms = results[1].rooms.slice().sort(SORT_FN.smart);
      var page = $("page-accounts");
      page.textContent = "";
      var box = h("div", { class: "box admin-box" }, h("h2", { text: "People" }),
        h("p", { class: "muted", text: "Two kinds of people work here. Owners and admins sign in to manage settings. Hosts, producers and guests don't sign in: each has a link to one session. Attendees aren't listed, because they register in VisionCast." }),
        roleLegend(),
        h("h3", { text: "Sign in here" }));

      // Filled in below: Add me to a session fills the form.
      var addSelf = function () {};
      d.accounts.forEach(function (a) { box.appendChild(accountRow(a, function () { addSelf(); })); });

      box.appendChild(h("h3", { text: "On a session" }));
      if (!d.crew.length) { box.appendChild(h("p", { class: "muted small", text: "No hosts, producers or guests yet." })); }
      var byRoom = {}, order = [];
      d.crew.forEach(function (m) { if (!byRoom[m.room]) { byRoom[m.room] = []; order.push(m.room); } byRoom[m.room].push(m); });
      var known = {};
      rooms.forEach(function (r) { known[r.id] = r; });
      order.sort(function (a, b) { return known[a] && known[b] ? SORT_FN.smart(known[a], known[b]) : 0; });
      order.forEach(function (roomId) {
        var members = byRoom[roomId].sort(function (a, b) { return ROLE_ORDER[a.role] - ROLE_ORDER[b.role]; });
        var r = known[roomId];
        var wrap = h("div", { class: "by-session" },
          h("div", { class: "by-session-head" }, h("strong", { text: members[0].roomTitle }), r ? statusTag(r) : null,
            h("button", { class: "mini", type: "button", text: "Open session", onclick: function () { session(roomId); } })));
        members.forEach(function (m) { wrap.appendChild(crewRow(m.room, m, accounts, m.title)); });
        box.appendChild(wrap);
      });

      var role = h("select", { id: "person-role" });
      var signIn = h("optgroup", { label: "Signs in to these settings" }), byLink = h("optgroup", { label: "Joins one session by link" });
      PEOPLE_ROLES.forEach(function (r) { (ROLE_HELP[r[0]] ? byLink : signIn).appendChild(h("option", { value: r[0], text: r[1] })); });
      role.appendChild(signIn);
      role.appendChild(byLink);
      role.value = "admin";
      var roleHelp = h("p", { class: "muted small", id: "person-role-help" });
      var room = h("select", { id: "person-room" });
      rooms.forEach(function (r) { room.appendChild(h("option", { value: r.id, text: r.title + " · " + new Date(r.startsAt).toLocaleDateString(undefined, { month: "short", day: "numeric" }) })); });
      var email = h("input", { id: "account-email", type: "email", maxlength: "254" });
      var name = h("input", { id: "account-name", maxlength: "80" });
      var title = h("input", { id: "person-title", maxlength: "80" });
      var roomField = field("Session", room), titleField = field("Title (optional)", title, "Shown on stage.");
      var emailField = field("Email", email), nameField = field("Name", name);
      var noSessions = h("p", { class: "muted small", text: "There are no sessions yet. Create one in the studio first." });
      var submit = h("button", { class: "btn btn-primary-inline", type: "submit", text: "Add" });
      function sync() {
        var crew = !!ROLE_HELP[role.value];
        roleHelp.textContent = PEOPLE_ROLES.filter(function (r) { return r[0] === role.value; })[0][2];
        show(roomField, crew && rooms.length > 0);
        show(titleField, crew);
        show(noSessions, crew && !rooms.length);
        submit.disabled = crew && !rooms.length;
        email.required = !crew;
        name.required = crew;
        emailField.querySelector("label").textContent = crew ? "Email (optional)" : "Email";
        nameField.querySelector("label").textContent = crew ? "Name" : "Name (optional)";
      }
      role.addEventListener("change", sync);
      sync();
      var form = h("form", { class: "admin-form", id: "person-form" }, h("h3", { text: "Add someone" }), h("div", { class: "field" }, h("label", { for: "person-role", text: "Role" }), role, roleHelp), roomField, noSessions, nameField, emailField, titleField, submit);
      addSelf = function () {
        role.value = "host";
        sync();
        name.value = mine.name || "";
        email.value = myEmail;
        form.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "center" });
        (rooms.length ? room : name).focus();
      };
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (ROLE_HELP[role.value]) {
          api("/rooms/" + encodeURIComponent(room.value) + "/crew", "POST", { name: name.value, title: title.value, email: email.value, role: role.value }).then(function (m) {
            accounts();
            saved("Send this link to " + m.name + ", and only to them: " + m.url);
          }).catch(fail);
          return;
        }
        api("/accounts", "POST", { email: email.value, name: name.value, role: role.value }).then(function (r) { accounts(); showLink(r.account.email, r.setPasswordUrl); }).catch(function (err) {
          if (err.code === "account_exists") { $("admin-error").textContent = "That person already has an account."; show($("admin-error"), true); } else { fail(err); }
        });
      });
      box.appendChild(form);
      page.appendChild(box);
    }).catch(fail);
  }

  function showLink(email, url) {
    saved("Send this link to " + email + ". It works once, for 3 days: " + url);
  }

  function activity() {
    go("activity");
    api("/activity").then(function (d) {
      var page = $("page-activity");
      page.textContent = "";
      var box = h("div", { class: "box admin-box" }, h("h2", { text: "Activity" }), h("p", { class: "muted", text: "Who did what, newest first." }));
      d.activity.forEach(function (row) {
        box.appendChild(h("div", { class: "file small", "data-activity": row.action }, h("div", {}, h("strong", { text: row.actor }), document.createTextNode(" " + row.action + (row.detail ? ": " + row.detail : ""))), h("span", { class: "muted", text: new Date(row.at).toLocaleString() })));
      });
      page.appendChild(box);
    }).catch(fail);
  }

  function me() {
    go("me");
    api("/me").then(function (d) {
      var page = $("page-me");
      page.textContent = "";
      var current = h("input", { id: "me-current", type: "password", autocomplete: "current-password" });
      var next = h("input", { id: "me-new", type: "password", autocomplete: "new-password", required: true });
      var form = h("form", {}, d.hasPassword ? h("label", { for: "me-current", text: "Current password" }) : null, d.hasPassword ? current : null,
        h("label", { for: "me-new", text: "New password, at least 12 characters" }), next, h("button", { class: "btn btn-primary-inline", type: "submit", text: "Change password" }));
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        api("/me/password", "POST", { current: current.value, newPassword: next.value }).then(function () { me(); saved("Changed. You've been signed out everywhere else."); }).catch(function (err) {
          $("admin-error").textContent = { wrong_password: "That's not your current password.", password_too_short: "Use at least 12 characters." }[err.code] || "That didn't save. Try again.";
          show($("admin-error"), true);
        });
      });
      page.appendChild(h("div", { class: "box admin-box" }, h("h2", { text: "Your account" }), h("p", { class: "muted", text: d.email + " · " + d.role }), form));
    }).catch(fail);
  }

  function brand() {
    go("brand");
    api("/brand").then(function (d) {
      $("b-accent").value = d.accent || "#c2462e";
      $("b-stage").value = d.stage || "#0d0c0a";
      $("b-mode").value = d.mode === "dark" ? "dark" : "";
      $("b-font").value = d.font || "";
      show($("b-logo"), !!d.logo);
      show($("b-logo-remove"), !!d.logo);
      show($("b-font-remove"), !!d.fontFile);
      show($("b-font-custom"), !!d.fontFile);
      $("b-font-state").textContent = d.fontFile ? "Your font is uploaded. Choose it above, under Font." : "No font uploaded.";
      if (d.logo) { $("b-logo").src = "/brand/logo?v=" + Date.now(); }
      paintHolding("before", d.holdingBefore);
      paintHolding("after", d.holdingAfter);
      $("brand-form").dataset.loaded = "1";
    }).catch(fail);
  }
  $("brand-form").addEventListener("submit", function (event) {
    event.preventDefault();
    api("/brand", "PUT", { accent: $("b-accent").value, stage: $("b-stage").value, mode: $("b-mode").value, font: $("b-font").value }).then(function () { saved("Saved. Open rooms have it now."); }).catch(fail);
  });
  $("b-logo-file").addEventListener("change", function () {
    var input = this;
    if (!input.files[0]) { return; }
    api("/brand/logo", "PUT", undefined, input.files[0]).then(function () { input.value = ""; brand(); saved("Logo saved."); }).catch(fail);
  });
  $("b-font-file").addEventListener("change", function () {
    var input = this;
    fetch("/admin/api/brand/font", { method: "PUT", body: input.files[0] }).then(function (res) {
      input.value = "";
      if (res.status === 401) { window.location.href = "/login"; return; }
      if (!res.ok) { $("admin-error").textContent = "That file isn't a font we can use, or it's over 8 MB."; show($("admin-error"), true); return; }
      brand();
      saved("Font uploaded. Choose it under Font and save.");
    }).catch(fail);
  });
  function holdingSlot(which) { return document.querySelector('[data-holding="' + which + '"]'); }
  function paintHolding(which, h) {
    var slot = holdingSlot(which);
    var preview = slot.querySelector(".holding-preview");
    var key = h ? String(h.v) : "";
    if (preview.dataset.v !== key) {
      preview.dataset.v = key;
      preview.textContent = "";
      if (h) {
        var src = "/brand/holding/" + which + "?v=" + encodeURIComponent(h.v);
        var node = document.createElement(h.mime.indexOf("video/") === 0 ? "video" : "img");
        if (node.tagName === "VIDEO") { node.muted = true; node.loop = true; node.autoplay = true; node.playsInline = true; node.setAttribute("muted", ""); node.setAttribute("playsinline", ""); }
        else { node.alt = which === "before" ? "Graphic before going live" : "Graphic after the session ends"; }
        node.src = src;
        preview.appendChild(node);
      }
    }
    show(preview, !!h);
    slot.querySelector(".holding-state").textContent = h
      ? (h.mime.indexOf("video/") === 0 ? "A looping video. Rooms show it without sound." : "An image.")
      : (which === "before" ? "None. Attendees see the session's title and countdown." : "None. The stage says the session has ended.");
    show(slot.querySelector("button"), !!h);
  }
  ["before", "after"].forEach(function (which) {
    var slot = holdingSlot(which);
    var input = slot.querySelector("input");
    input.addEventListener("change", function () {
      if (!input.files[0]) { return; }
      if (input.files[0].size > 40 * 1024 * 1024) { input.value = ""; $("admin-error").textContent = "That file is over 40 MB."; show($("admin-error"), true); return; }
      saved("Uploading…");
      fetch("/admin/api/brand/holding/" + which, { method: "PUT", body: input.files[0] }).then(function (res) {
        input.value = "";
        if (res.status === 401) { window.location.href = "/login"; return; }
        if (!res.ok) {
          $("admin-error").textContent = res.status === 413 ? "That file is over 40 MB." : "That file isn't an image or video we can use. Use PNG, JPEG, WebP, GIF, MP4 or WebM.";
          show($("admin-error"), true);
          show($("admin-saved"), false);
          return;
        }
        brand();
        saved("Saved. Open rooms have it now.");
      }).catch(fail);
    });
    slot.querySelector("button").addEventListener("click", function () {
      api("/brand/holding/" + which + "/remove", "POST").then(function () { brand(); saved("Removed."); }).catch(fail);
    });
  });
  $("b-font-remove").addEventListener("click", function () { api("/brand/font/remove", "POST").then(function () { brand(); saved("Font removed."); }).catch(fail); });
  $("b-logo-remove").addEventListener("click", function () { api("/brand/logo/remove", "POST").then(function () { brand(); saved("Logo removed."); }).catch(fail); });

  function keys() {
    go("keys");
    api("/saved-destinations").then(function (d) {
      var page = $("page-keys");
      page.textContent = "";
      page.appendChild(h("p", { class: "muted small" }, document.createTextNode("Prefer to connect an account instead of pasting keys? "), h("button", { class: "mini", type: "button", text: "Platform accounts", onclick: function () { platforms(); } }), document.createTextNode(".")));
      var form = h("form", {});
      d.destinations.forEach(function (row) {
        form.appendChild(h("div", { class: "dest", "data-saved": row.platform },
          h("strong", { text: row.label }), document.createTextNode(" "), h("span", { class: "muted small", text: row.keySet ? "(Key saved)" : "(No key)" }),
          h("p", { class: "muted small", text: row.help }),
          h("label", { text: "Server" }), h("input", { name: row.platform + "-server", value: row.server, placeholder: "rtmps://", spellcheck: "false" }),
          h("label", { text: "Stream key" }), h("input", { type: "password", autocomplete: "off", name: row.platform + "-key", placeholder: row.keySet ? "Leave empty to keep it" : "Stream key" }),
          row.keySet ? h("label", { class: "check" }, h("input", { type: "checkbox", name: row.platform + "-clear" }), document.createTextNode(" Remove the saved key")) : null));
      });
      form.appendChild(h("button", { class: "btn btn-primary-inline", type: "submit", text: "Save keys" }));
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        var rows = d.destinations.map(function (row) {
          var clear = form.elements[row.platform + "-clear"];
          return { platform: row.platform, server: form.elements[row.platform + "-server"].value.trim(), key: form.elements[row.platform + "-key"].value.trim(), clearKey: !!(clear && clear.checked) };
        });
        api("/saved-destinations", "PUT", { destinations: rows }).then(function () { keys(); saved("Saved."); }).catch(fail);
      });
      page.appendChild(h("div", { class: "box admin-box" }, h("h2", { text: "Saved stream keys" }),
        h("p", { class: "muted", text: "Optional. For keys you reuse across sessions. You still turn a platform on per session. LinkedIn and Instagram issue a new key for each stream, so they're set per session." }), form));
    }).catch(fail);
  }

  var LINKEDIN_REGIONS = ["WEST_US", "EAST_US_NORTH", "EAST_US_SOUTH", "CENTRAL_US", "SOUTH_CENTRAL_US", "SOUTH_AMERICA", "NORTH_EUROPE", "WEST_EUROPE"];
  var CONNECT_OUTCOMES = {
    connected: ["ok", "Connected."],
    declined: ["error", "The sign-in was cancelled at the platform, so nothing changed."],
    expired: ["error", "That sign-in took too long or was already used. Press Connect again."],
    failed: ["error", "The platform didn't accept the sign-in. Check the client ID, secret and redirect URL, and that the app has the API access it needs."]
  };
  function select(name, options, value) {
    var node = h("select", { name: name });
    options.forEach(function (o) { node.appendChild(h("option", { value: o[0], text: o[1], selected: o[0] === value })); });
    return node;
  }
  function platformBox(p) {
    var form = h("form", { "data-platform": p.platform });
    var extra = [];
    if (p.platform === "youtube") {
      extra.push(h("label", { text: "Who can watch" }), select("privacy", [["public", "Public"], ["unlisted", "Unlisted"], ["private", "Private"]], p.privacy));
    }
    if (p.platform === "linkedin") {
      extra.push(h("label", { text: "Go live as" }), select("target", [["member", "A member, on their profile"], ["organization", "A Page, as its admin"]], p.target));
      if (p.target === "organization" && p.owners.length) {
        extra.push(h("label", { text: "Page" }), select("owner", p.owners.map(function (o) { return [o.urn, o.name]; }), p.owner || p.owners[0].urn));
      }
      extra.push(h("label", { text: "Ingest region" }), select("region", LINKEDIN_REGIONS.map(function (r) { return [r, r.replace(/_/g, " ").toLowerCase()]; }), p.region || "WEST_US"));
    }
    if (p.platform === "meta" && p.owners.length) {
      extra.push(h("label", { text: "Page" }), select("owner", p.owners.map(function (o) { return [o.urn, o.name]; }), p.owner || p.owners[0].urn));
    }
    if (p.platform === "x") {
      extra.push(h("label", { text: "Ingest region" }), h("input", { name: "region", value: p.region, placeholder: "us-west-1", spellcheck: "false" }));
    }
    form.appendChild(h("p", { class: "muted small", text: p.help }));
    form.appendChild(copyable("Redirect URL", p.redirectUri));
    form.appendChild(h("p", { class: "muted small", text: "Add this redirect URL to the app at the platform." }));
    form.appendChild(h("label", { text: "Client ID" }));
    form.appendChild(h("input", { name: "clientId", value: p.clientId, autocomplete: "off", spellcheck: "false" }));
    form.appendChild(h("label", {}, document.createTextNode("Client secret "), h("span", { class: "muted small", text: p.secretSet ? "(Saved)" : "(Not set)" })));
    form.appendChild(h("input", { type: "password", name: "clientSecret", autocomplete: "off", placeholder: p.secretSet ? "Leave empty to keep it" : "Client secret" }));
    extra.forEach(function (node) { form.appendChild(node); });
    form.appendChild(h("button", { class: "btn btn-primary-inline", type: "submit", text: "Save" }));
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var value = function (name) { var el = form.elements[name]; return el ? el.value.trim() : ""; };
      api("/platforms/" + p.platform, "PUT", { clientId: value("clientId"), clientSecret: value("clientSecret"), privacy: value("privacy"), target: value("target"), owner: value("owner"), region: value("region") })
        .then(function (r) { platforms(); saved(r.connected ? "Saved." : "Saved. Now connect the account."); }).catch(fail);
    });
    var status = h("div", { class: "file" },
      h("div", {}, h("strong", { text: p.connected ? "Connected" : "Not connected" }), p.account ? h("div", { class: "muted small", text: p.account }) : null),
      h("div", { class: "acts" },
        h("button", { class: "mini", type: "button", text: p.connected ? "Connect again" : "Connect", disabled: !(p.clientId && p.secretSet), onclick: function () {
          api("/platforms/" + p.platform + "/connect", "POST").then(function (r) { window.location.href = r.url; }).catch(fail);
        } }),
        p.connected ? armed("Disconnect", function () { api("/platforms/" + p.platform + "/disconnect", "POST").then(function () { platforms(); saved("Disconnected. Sessions using it need a stream key instead."); }).catch(fail); }, "danger") : null));
    return h("div", { class: "box admin-box", "data-platform-box": p.platform }, h("h3", { text: p.label }), status, form);
  }
  function platforms(outcome) {
    go("platforms");
    api("/platforms").then(function (d) {
      var page = $("page-platforms");
      page.textContent = "";
      page.appendChild(h("div", { class: "box admin-box" }, h("h2", { text: "Platform accounts" }),
        h("p", { class: "muted", text: "Optional, instead of pasting stream keys. Register your own app with YouTube, LinkedIn, X or Facebook and get its live streaming API approved there yourself; this project doesn't come with access. Enter the app's client ID and secret here and connect the channel, profile, Page or account once. Then turn the platform on for a session with \"Go live through the connected account\": the session makes its own event there, publishes it once the stream arrives and ends it afterwards. Instagram has no public API for going live, so it stays a stream key on the session." })));
      d.platforms.forEach(function (p) { page.appendChild(platformBox(p)); });
      var shown = outcome && CONNECT_OUTCOMES[outcome];
      if (shown && shown[0] === "ok") { saved(shown[1]); }
      else if (shown) { $("admin-error").textContent = shown[1]; show($("admin-error"), true); }
    }).catch(fail);
  }

  document.querySelectorAll("[data-page]").forEach(function (b) {
    b.addEventListener("click", function () {
      window.location.hash = "";
      ({ sessions: sessions, brand: brand, keys: keys, platforms: platforms, accounts: accounts, activity: activity, me: me })[b.dataset.page]();
    });
  });
  $("sign-out").addEventListener("click", function () {
    fetch("/logout", { method: "POST" }).then(function () { window.location.href = "/login"; });
  });

  api("/me").then(function (who) {
    myEmail = who.email;
    mine = who;
    $("who").textContent = who.email;
    show($("who"), true);
    show($("nav-accounts"), who.role === "owner");
    return api("/rooms");
  }).then(function (d) {
    publicUrl = d.publicUrl;
    show($("main"), true);
    var wanted = window.location.hash.slice(1);
    var back = /^platforms-[a-z]+-([a-z]+)$/.exec(wanted);
    if (back) { window.location.hash = ""; platforms(back[1]); }
    else if (wanted) { session(wanted); } else { sessions(); }
  }).catch(function (err) {
    if (err.message === "signed out") { return; }
    show($("main"), true);
    $("admin-error").textContent = "This page couldn't load. Check your connection and reload it.";
    show($("admin-error"), true);
  });
})();
