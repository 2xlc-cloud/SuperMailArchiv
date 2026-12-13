"use strict";
const $ = selector => document.querySelector(selector);
const main = $("main"), rows = $("#rows"), reader = $("#reader");
let token = "", accounts = [], account = "", folder = "", offset = 0, query = "";
let listId = 0, mailId = 0, treeId = 0;

function element(tag, text, cls = "") {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}
function button(label, action, cls) {
  const node = element("button", label, cls);
  node.onclick = action;
  return node;
}
function logout(message = "Abgemeldet") {
  ++treeId; ++listId; ++mailId;
  token = account = folder = query = $("#query").value = "";
  accounts = [];
  main.hidden = true;
  main.className = "";
  for (const node of [rows, reader, $("nav"), $("#scope")]) node.replaceChildren();
  $("#login").hidden = false;
  $("#notice").textContent = message;
  $("#code").focus();
}
async function request(path, params = {}, binary = false) {
  const response = await fetch(path + "?" + new URLSearchParams(params), {
    headers: {Authorization: "Bearer " + token}
  }).catch(() => { throw Error("Keine Verbindung. Ist der Webzugriff aktiv?"); });
  if (response.status === 401) {
    logout("Zugangscode ungültig oder abgelaufen.");
    throw Error("Bitte erneut anmelden.");
  }
  if (!response.ok) throw Error(response.status === 404 ? "Nachricht nicht mehr vorhanden." :
    response.status === 400 ? "Bitte Suchanfrage prüfen oder kürzen." : "Archiv konnte nicht gelesen werden.");
  return binary ? response.blob() : response.json();
}
function folderName(name) { return name === "INBOX" ? "Posteingang" : name; }
function navigation() {
  const nav = $("nav");
  nav.replaceChildren();
  const total = a => a.folders.reduce((sum, f) => sum + f[3], 0);
  function add(label, count, key = "", name = "", hint = "") {
    const item = button("", () => {
      account = key; folder = name;
      navigation();
      loadList();
    }, name ? "folder" : "account");
    item.title = hint || label;
    item.append(element("span", label, "cut"), element("small", count.toLocaleString("de-DE")));
    if (account === key && folder === name) {
      item.classList.add("active");
      $("#scope").textContent = label;
      $("#scope").title = item.title;
    }
    nav.append(item);
  }
  add("Alle Nachrichten", accounts.reduce((sum, a) => sum + total(a), 0));
  for (const a of accounts) {
    add(a.name, total(a), a.key, "", a.name + " · " + a.host);
    for (const [name,,,count] of a.folders) add(folderName(name), count, a.key, name);
  }
}
async function refresh() {
  const id = ++treeId;
  try {
    const data = await request("/tree");
    if (id !== treeId) return;
    accounts = data;
    if (!accounts.some(a => a.key === account && (!folder || a.folders.some(f => f[0] === folder)))) {
      account = folder = "";
    }
    $("#login").hidden = true;
    main.hidden = false;
    navigation();
    loadList();
  } catch (error) {
    if (id === treeId) {
      if (main.hidden) $("#notice").textContent = error.message;
      else alert(error.message);
    }
  }
}
function date(seconds, full = false) {
  return new Date(seconds * 1000).toLocaleString("de-DE", {
    dateStyle: full ? "long" : "short", timeStyle: "short"
  });
}
async function loadList(start = 0) {
  const id = ++listId;
  ++mailId;
  main.className = "";
  offset = start;
  $("#prev").disabled = $("#next").disabled = true;
  $("#range").textContent = "";
  reader.replaceChildren(element("p", "Wähle eine Nachricht aus.", "empty"));
  rows.replaceChildren(element("p", "Laden …", "empty"));
  try {
    const data = await request("/list", {account, folder, offset, q: query, sort: $("#sort").value});
    if (id !== listId) return;
    rows.replaceChildren();
    for (const mail of data.rows) {
      const row = button("", () => openMail(mail.key, row), "row");
      const line = element("span", "", "line");
      line.append(element("b", mail.sender || "Unbekannt"), element("time", date(mail.sent)));
      row.append(line, element("span", (mail.has_attachments ? "📎 " : "") + (mail.subject || "(Ohne Betreff)"), "cut"));
      rows.append(row);
    }
    const n = data.rows.length;
    if (!n) rows.append(element("p", query ? "Keine Treffer" : "Keine Nachrichten", "empty"));
    $("#range").textContent = n ? (offset + 1) + " – " + (offset + n) : "";
    $("#next").disabled = !data.more;
    if (n && !matchMedia("(max-width:740px)").matches) rows.firstChild.click();
  } catch (error) {
    if (id === listId) rows.replaceChildren(element("p", error.message, "empty"));
  } finally {
    if (id === listId) $("#prev").disabled = !offset;
  }
}
async function download(key, name, index) {
  try {
    const blob = await request(index === undefined ? "/eml" : "/file", {key, index}, true);
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name.replace(/[<>:"/\\|?*]/g, "_");
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  } catch (error) { alert(error.message); }
}
async function openMail(key, row) {
  const id = ++mailId;
  $(".row.active")?.classList.remove("active");
  row.classList.add("active");
  main.className = "reading";
  $("article").scrollTop = 0;
  reader.textContent = "Laden …";
  try {
    const mail = await request("/mail", {key});
    if (id !== mailId) return;
    reader.replaceChildren(element("h2", mail.subject || "(Ohne Betreff)"),
      element("b", mail.sender), element("p", "An " + mail.recipient),
      element("p", date(mail.sent, true) + " · " + Math.ceil(mail.size / 1024) + " KB"),
      element("small", mail.user + " / " + folderName(mail.folder)), element("br", ""),
      button("↓ Original (.eml)", () => download(key, key + ".eml")));
    mail.files.forEach((name, i) => reader.append(button("↓ " + name, () => download(key, name, i))));
    reader.append(element("div", mail.body || "(Kein Nachrichtentext)", "body"));
  } catch (error) { if (id === mailId) reader.textContent = error.message; }
}
$("#login").onsubmit = event => {
  event.preventDefault();
  token = $("#code").value.trim();
  $("#code").value = "";
  $("#notice").textContent = "Archiv wird geöffnet …";
  refresh();
};
$("#search").onsubmit = event => {
  event.preventDefault();
  query = $("#query").value.trim();
  loadList();
};
$("#query").onsearch = () => { if (!$("#query").value && query) { query = ""; loadList(); } };
$("#sort").onchange = () => loadList();
$("#prev").onclick = () => loadList(Math.max(0, offset - 40));
$("#next").onclick = () => loadList(offset + rows.children.length);
$("#refresh").onclick = refresh;
$("#logout").onclick = () => logout();
$("#menu").onclick = () => main.className = "folders";
$("#back").onclick = () => main.className = "";
