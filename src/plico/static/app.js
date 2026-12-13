// Plico : script de la page (servi à part : la politique de sécurité interdit tout script écrit dans la page).
const $ = (s, root = document) => root.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

// Menu des projets sur mobile : bouton ☰, fermé par le fond sombre ou en changeant de page.
const menuButton = () => `<button class="menu-btn" type="button" aria-label="Projets" title="Projets">☰</button>`;
const mobileTop = () => `<div class="mobile-top">${menuButton()}<img src="/assets/logo.svg" alt=""><b>Plico</b></div>`;
document.addEventListener("click", (e) => {
  if (e.target.closest(".menu-btn")) document.body.classList.toggle("drawer-open");
  else if (e.target.id === "backdrop" || e.target.closest(".project-item")) document.body.classList.remove("drawer-open");
});
window.addEventListener("hashchange", () => document.body.classList.remove("drawer-open"));

const ROLE_SHORT = {soumissionnaire: "Je réponds", acheteur: "J'achète"};  // « Soumission » se lisait « soumis »
const ROLE_TITLES = {soumissionnaire: "Je réponds", acheteur: "J'achète"};
const STATUS_LABELS = {
  en_preparation: "En préparation", soumis: "Soumis", gagne: "Gagné", perdu: "Perdu", abandonne: "Abandonné",
  en_redaction: "En rédaction", publie: "Publié", analyse_des_offres: "Analyse des offres",
  attribue: "Attribué", annule: "Annulé",
};
const EXAMPLES = {
  soumissionnaire: [
    "Quel est le montant de la caution provisoire ?", "Quelle est la date limite de dépôt des offres ?",
    "Quelles pièces administratives sont exigées ?", "Quel est le délai d'exécution ?",
    "Quels sont les critères d'évaluation des offres ?",
  ],
  acheteur: [
    "Quels critères d'évaluation sont prévus ?", "Quel est le délai de validité des offres ?",
    "Quelles pièces sont exigées des candidats ?", "Les dates sont-elles cohérentes entre les documents ?",
    "Quel est le montant de la caution provisoire ?",
  ],
};
// Marché privé : pas de caution ni d'ouverture des plis, mais paiement, garanties, livraison.
const EXAMPLES_PRIVE = {
  soumissionnaire: [
    "Quelle est la date limite de remise de l'offre ?", "Quelles sont les conditions de paiement ?",
    "Quelle garantie est exigée ?", "Quels éléments dois-je joindre à mon offre ?",
    "Y a-t-il des pénalités de retard ?",
  ],
  acheteur: [
    "Quels critères de choix sont prévus ?", "Quelle durée de validité est demandée pour les offres ?",
    "Les conditions de paiement sont-elles précisées ?", "Les dates sont-elles cohérentes entre les documents ?",
    "Quelles garanties sont demandées ?",
  ],
};
const examplesFor = (project) => (project.market_type === "prive" ? EXAMPLES_PRIVE : EXAMPLES)[project.role];

const state = {meta: null, projects: [], project: null, documents: [], tab: "questions", mode: "agent",
               docFilter: null, uploading: 0,
               // Conversation ouverte : undefined = pas encore choisie, null = nouvelle.
               conversationId: undefined, conversations: [], messages: [],
               // Fiche : celle du projet ouvert, et les générations en cours (par projet).
               fiche: undefined, labels: {}, ficheJobs: {}, ficheErrors: {}, ficheApplied: null,
               // Propositions de l'agent connues (statut à jour), et question à envoyer à l'ouverture.
               proposals: {}, pendingQuestion: null};

// Message lisible pour une réponse en erreur : celui du serveur s'il en donne un, sinon selon le code
// (un proxy ou une coupure peut renvoyer une page HTML sans message).
const STATUS_MESSAGES = {
  413: "Fichier ou envoi trop volumineux.",
  429: "Trop de requêtes en peu de temps : patientez quelques minutes, puis réessayez.",
  502: "Plico redémarre ou est en maintenance : réessayez dans un instant.",
  503: "Service momentanément indisponible : réessayez dans un instant.",
  504: "Le serveur a mis trop de temps à répondre : réessayez dans un instant.",
};
function errorFor(response, body) {
  const detail = typeof body?.detail === "string" ? body.detail : null;
  const error = new Error(detail || STATUS_MESSAGES[response.status]
    || (response.status >= 500 ? `Erreur du serveur (code ${response.status}) : réessayez dans un instant.`
                               : `Requête refusée (code ${response.status}).`));
  error.status = response.status;
  error.body = body || {};
  return error;
}
const NETWORK_ERROR = () => new Error(navigator.onLine === false
  ? "Pas de connexion internet : réessayez quand elle sera revenue."
  : "Le serveur ne répond pas : vérifiez votre connexion, puis réessayez.");

async function api(path, options = {}) {
  if (options.json !== undefined) {
    options = {...options, body: JSON.stringify(options.json),
               headers: {"Content-Type": "application/json"}};
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {  // le serveur est arrêté ou la connexion est coupée
    throw NETWORK_ERROR();
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    // Session expirée ou absente : retour à l'écran de connexion (sauf pendant la connexion elle-même).
    if (response.status === 401 && !path.startsWith("/api/auth/")) showLogin();
    throw errorFor(response, body);
  }
  return body;
}

// Téléchargement authentifié (export…) : on passe par fetch pour pouvoir afficher une erreur lisible.
async function download(path, filename) {
  let response;
  try { response = await fetch(path); } catch { throw NETWORK_ERROR(); }
  if (!response.ok) throw errorFor(response, await response.json().catch(() => ({})));
  const url = URL.createObjectURL(await response.blob());
  const link = Object.assign(document.createElement("a"), {href: url, download: filename});
  document.body.append(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// Bandeau « pas de connexion » : visible tant que le navigateur est hors ligne.
const updateOnline = () => {
  const offline = navigator.onLine === false;
  $("#offline").hidden = !offline;
  document.body.classList.toggle("is-offline", offline);
};
window.addEventListener("online", () => { updateOnline(); showNotice("Connexion rétablie."); });
window.addEventListener("offline", updateOnline);
updateOnline();
$("#foot-year").textContent = new Date().getFullYear();

// Traitement long (import, fiche) : le serveur répond tout de suite par une tâche, faite en
// arrière-plan ; on la suit jusqu'au bout. `onWait` reçoit la tâche à chaque nouvelle.
async function runJob(path, options, onWait) {
  return waitJob(await api(path, options), onWait);
}

// Suivre une tâche déjà lancée (par exemple l'import de l'avis après « Créer le projet »).
async function waitJob(job, onWait) {
  const started = Date.now();
  while (job.status === "queued" || job.status === "running") {
    onWait?.(job);
    await new Promise((resolve) => setTimeout(resolve, Math.min(3000, 700 + (Date.now() - started) / 10)));
    job = await api(`/api/jobs/${job.id}`);
  }
  if (job.status === "failed") throw new Error(job.error || "Le traitement a échoué.");
  return job.result;
}

// Réponse en flux (agent) : une ligne JSON par événement. `onEvent` reçoit les étapes au fil
// de l'eau ; la fonction renvoie l'événement final « answer », ou lève l'erreur reçue.
async function streamApi(path, json, onEvent) {
  let response;
  try {
    response = await fetch(path, {method: "POST", body: JSON.stringify(json),
                                  headers: {"Content-Type": "application/json"}});
  } catch {
    throw NETWORK_ERROR();
  }
  if (!response.ok) {  // refus avant le début du flux (projet introuvable, quota, clé manquante…)
    const body = await response.json().catch(() => ({}));
    if (response.status === 401) showLogin();
    throw errorFor(response, body);
  }
  const reader = response.body.getReader(), decoder = new TextDecoder();
  let buffer = "", answer = null;
  for (;;) {
    let chunk;
    try { chunk = await reader.read(); }
    catch { throw new Error("La connexion au serveur a été coupée pendant l'analyse."); }
    buffer += decoder.decode(chunk.value || new Uint8Array(), {stream: !chunk.done});
    let end;
    while ((end = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, end).trim();
      buffer = buffer.slice(end + 1);
      if (!line) continue;
      const event = JSON.parse(line);
      if (event.type === "error") throw new Error(event.detail);
      if (event.type === "answer") answer = event; else onEvent(event);
    }
    if (chunk.done) break;
  }
  if (!answer) throw new Error("L'analyse s'est interrompue avant la réponse.");
  return answer;
}

// Succès d'une action (tâches ajoutées…) : notification verte qui disparaît seule.
function showNotice(message) { showError(message, "notice"); }

// Erreur d'une action ponctuelle (supprimer, enregistrer…) : notification qui disparaît seule.
function showError(message, kind = "") {
  const toast = document.createElement("div");
  toast.className = `toast ${kind}`;
  toast.innerHTML = `${esc(message)}<button aria-label="Fermer">✕</button>`;
  toast.querySelector("button").onclick = () => toast.remove();
  $("#toasts").append(toast);
  setTimeout(() => toast.remove(), 10000);
}
// Filet de sécurité : aucune erreur ne doit passer inaperçue.
window.addEventListener("unhandledrejection", (e) => showError(e.reason?.message || String(e.reason)));
window.addEventListener("error", (e) => showError(`Erreur dans la page : ${e.message}`));

// --- Dates ------------------------------------------------------------------
function formatDate(iso) {
  return new Date(iso).toLocaleString("fr-FR", {dateStyle: "long", timeStyle: "short"});
}
// Échéance d'une tâche : la date seule quand aucune heure n'est donnée (minuit).
function formatDue(iso) {
  const d = new Date(iso);
  return d.getHours() || d.getMinutes() ? formatDate(iso) : d.toLocaleDateString("fr-FR", {dateStyle: "long"});
}
function deadlineBadge(iso) {
  if (!iso) return "";
  const days = Math.ceil((new Date(iso) - new Date()) / 86400000);
  const [cls, label] = days < 0 ? ["due-past", "échu"]
    : days === 0 ? ["due-soon", "aujourd'hui"]
    : [days <= 7 ? "due-soon" : days <= 21 ? "due-near" : "", `J-${days}`];
  return `<span class="badge ${cls}" title="Date limite : ${esc(formatDate(iso))}">${label}</span>`;
}
function toLocalInput(iso) {  // ISO -> valeur pour <input type="datetime-local">
  if (!iso) return "";
  const d = new Date(iso);
  return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

// --- Gabarits communs des pages hors projet (Veille, Mes pièces, Administration) ---------
const pageHead = (title, intro = "", actions = "") => `<div class="page-head"><div><h1>${esc(title)}</h1>
    ${intro ? `<p>${intro}</p>` : ""}</div>${actions ? `<div class="head-actions">${actions}</div>` : ""}</div>`;
const showPageLoading = (text = "Chargement…") => {
  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col"><p class="loading"><span class="spinner"></span>${esc(text)}</p></div></div>`;
};
const showPageError = (message) => {
  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col"><div class="error-box">${esc(message)}
    <div style="margin-top:8px"><button type="button" class="compact" data-retry>Réessayer</button></div></div></div></div>`;
};
document.addEventListener("click", (e) => { if (e.target.closest("[data-retry]")) render(); });
document.addEventListener("click", (e) => { if (e.target.closest("[data-new-project]")) openProjectDialog(); });
const emptyState = (text) => `<div class="empty-state">${text}</div>`;

// --- Navigation : #/p/12 ou #/p/12/documents -----------------------------------
function route() {
  const match = location.hash.match(/^#\/p\/(\d+)(?:\/(documents|questions|suivi|dossier))?/);
  return match ? {id: Number(match[1]), tab: match[2] || null} : {id: null, tab: null};
}
window.addEventListener("hashchange", render);

async function loadProjects() {
  state.projects = await api("/api/projects");
  renderProjectList();
}

// Projets terminés (gagnés, perdus, abandonnés…) : rangés à part, sous « Projets clos ».
const CLOSED_STATUSES = new Set(["gagne", "perdu", "abandonne", "attribue", "annule"]);
const isClosed = (p) => CLOSED_STATUSES.has(p.status);
const STATUS_DOT = {soumis: "wait", gagne: "won", attribue: "won", perdu: "", abandonne: "", annule: ""};
const statusDot = (p) => `<span class="dot ${STATUS_DOT[p.status] ?? "live"}" title="${esc(STATUS_LABELS[p.status] || p.status)}"></span>`;
// Échéance à afficher : la plus proche entre la date limite et la prochaine tâche du suivi.
const nextDate = (p) => (p.next_due && (!p.deadline || new Date(p.next_due) < new Date(p.deadline)) ? p.next_due : p.deadline);
let showClosed = false;

function renderProjectList() {
  const filter = $("#filter").value.trim().toLowerCase();
  const matching = state.projects.filter((p) =>
    !filter || [p.name, p.reference, p.organization].some((v) => (v || "").toLowerCase().includes(filter)));
  const current = route().id;
  const open = matching.filter((p) => !isClosed(p));
  const closed = matching.filter(isClosed);
  // Une recherche montre tout ; le projet ouvert reste visible même s'il est clos.
  const visible = filter || showClosed ? matching : [...open, ...closed.filter((p) => p.id === current)];
  const item = (p) => `<li>
      <a class="project-item ${p.id === current ? "active" : ""}" href="#/p/${p.id}" style="text-decoration:none;color:inherit"
         title="${esc(p.name)}">
        <span class="name-row">${statusDot(p)}<span class="name">${esc(p.name)}</span>
          ${isClosed(p) ? "" : deadlineBadge(nextDate(p))}</span>
        <span class="meta"><span class="sub">${esc(ROLE_SHORT[p.role])}${p.market_type ? ` · ${p.market_type === "prive" ? "Privé" : "Public"}` : ""}
          · ${esc(STATUS_LABELS[p.status] || p.status)}</span>
          ${p.pending_proposals ? `<span class="badge to-validate" title="Propositions de l'agent à valider">À valider</span>` : ""}</span>
      </a></li>`;
  const hidden = filter ? 0 : closed.length - visible.filter(isClosed).length;
  $("#project-count").textContent = state.projects.length ? `${open.length} en cours` : "";
  $("#projects").innerHTML = (visible.length ? visible.map(item).join("")
      : `<li class="muted" style="padding:8px 10px;font-size:13.5px">${state.projects.length ? "Aucun projet ne correspond." : "Aucun projet pour l'instant."}</li>`)
    + (!filter && closed.length ? `<li><button type="button" class="closed-toggle" data-toggle-closed>${showClosed
        ? "Masquer les projets clos" : `Afficher les projets clos (${hidden})`}</button></li>` : "");
}
$("#filter").addEventListener("input", renderProjectList);
$("#projects").addEventListener("click", (e) => {
  if (!e.target.closest("[data-toggle-closed]")) return;
  showClosed = !showClosed;
  renderProjectList();
});

async function render() {
  const {id, tab} = route();
  renderProjectList();
  for (const page of ["veille", "pieces", "admin"]) $(`#nav-${page}`).classList.toggle("on", location.hash === `#/${page}`);
  $("#nav-home").classList.toggle("on", !id && !["#/veille", "#/pieces", "#/admin"].includes(location.hash));
  $("#main").onclick = null;  // chaque page pose son propre gestionnaire
  if (location.hash === "#/veille") return renderVeille();
  if (location.hash === "#/pieces") return renderPieces();
  if (location.hash === "#/admin") return renderAdmin();
  if (!id) return renderHome();
  try {
    if (state.project?.id !== id) {
      state.docFilter = null;
      state.conversationId = undefined; state.conversations = []; state.messages = [];
      state.fiche = undefined; state.ficheApplied = null;
      $("#main").innerHTML = `<div class="page">${mobileTop()}<p class="muted"><span class="spinner"></span>Chargement du projet…</p></div>`;
    }
    [state.project, state.documents] = await Promise.all([
      api(`/api/projects/${id}`), api(`/api/projects/${id}/documents`)]);
  } catch (error) {
    return showPageError(error.message);
  }
  // Sans document, on ouvre directement l'onglet Documents : c'est la seule chose à faire.
  state.tab = tab || (state.documents.length ? "fiche" : "documents");
  renderProject();
}

// --- Tableau de bord : ce qui demande votre attention, tous projets confondus ----------
const ICON = {
  folder: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>`,
  clock: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>`,
  check: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 11l3 3 8-8"/><path d="M20 12v6a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h9"/></svg>`,
  search: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>`,
  plus: `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>`,
};
const dayBox = (iso) => {
  const d = new Date(iso), days = Math.ceil((d - new Date()) / 86400000);
  const cls = days < 0 ? "late" : days <= 3 ? "soon" : "";
  return `<span class="when ${cls}" title="${esc(formatDate(iso))}"><b>${d.getDate()}</b>
    <small>${d.toLocaleDateString("fr-FR", {month: "short"}).replace(".", "")}</small></span>`;
};
const relativeDay = (iso) => {
  const days = Math.ceil((new Date(iso) - new Date()) / 86400000);
  return days < 0 ? `en retard de ${-days} j` : days === 0 ? "aujourd'hui" : days === 1 ? "demain" : `dans ${days} jours`;
};

function renderHome() {
  state.project = null;
  const day = new Date().toLocaleDateString("fr-FR", {weekday: "long", day: "numeric", month: "long", year: "numeric"});
  const today = day.charAt(0).toUpperCase() + day.slice(1);  // « Mardi 8 décembre 2026 » : le mois reste en minuscule
  const open = state.projects.filter((p) => !isClosed(p));
  const left = (p) => { const d = nextDate(p); return d ? new Date(d) - new Date() : null; };
  const soon = open.filter((p) => left(p) !== null && left(p) >= 0 && left(p) < 7 * 86400000);
  const late = open.filter((p) => left(p) !== null && left(p) < 0);
  const toValidate = open.reduce((n, p) => n + (p.pending_proposals || 0), 0);
  const kpi = (icon, label, value, note, cls = "") =>
    `<div class="kpi ${cls}"><span class="k-label">${icon}${label}</span>
      <span class="k-value">${value}</span><span class="k-note">${note}</span></div>`;
  const head = `<div class="dash-head"><div><p class="date">${esc(today)}</p><h1>Tableau de bord</h1>
      <p>${open.length ? "Ce qui demande votre attention sur vos appels d'offres." : "Bienvenue sur Plico."}</p></div>
      <button class="primary" data-new-project>${ICON.plus}Nouveau projet</button></div>`;

  if (!state.projects.length) {
    $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="dash">${head}
      <section class="card"><div class="card-head"><h2>Premiers pas</h2></div>
        <div class="onboard">
          <div><span class="n">1</span><b>Créez un projet</b><span>Un projet par appel d'offres, que vous y répondiez ou que vous le publiiez.</span></div>
          <div><span class="n">2</span><b>Ajoutez le dossier</b><span>Déposez les PDF (RC, CPS, BPU, avenants) : texte et pages scannées sont lus.</span></div>
          <div><span class="n">3</span><b>Analysez et préparez</b><span>Fiche de synthèse, questions sourcées, checklist des pièces et échéancier.</span></div>
        </div></section>
      <section class="card"><div class="card-head"><h2>Veille des appels d'offres</h2><a href="#/veille">Configurer →</a></div>
        <p class="card-empty">Présentez votre entreprise et choisissez vos pays : chaque matin, Plico vous signale les avis qui vous correspondent.</p></section>
      </div></div>`;
    return;
  }

  const projectRows = [...open].sort((a, b) => {
    const da = nextDate(a), db = nextDate(b);
    return (da ? new Date(da) : Infinity) - (db ? new Date(db) : Infinity);
  }).slice(0, 8).map((p) => `<li><a class="row" href="#/p/${p.id}">${statusDot(p)}
      <span class="main"><span class="title" style="display:block">${esc(p.name)}</span>
        <span class="sub" style="display:block">${esc([ROLE_SHORT[p.role], STATUS_LABELS[p.status] || p.status, p.organization].filter(Boolean).join(" · "))}</span></span>
      <span class="side">${p.pending_proposals ? `<span class="badge to-validate">À valider</span>` : ""}
        <span class="badge" title="Documents">${p.document_count} doc.</span>${deadlineBadge(nextDate(p))}</span></a></li>`).join("");

  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="dash">${head}
    <div class="kpis">
      ${kpi(ICON.folder, "Projets en cours", open.length, `${state.projects.length - open.length} clos`)}
      ${kpi(ICON.clock, "Échéances sous 7 jours", soon.length,
            late.length ? `${late.length} date${late.length > 1 ? "s" : ""} dépassée${late.length > 1 ? "s" : ""}` : soon.length ? "à surveiller de près" : "rien d'urgent",
            soon.length ? "alert" : "")}
      ${kpi(ICON.check, "Propositions à valider", toValidate, toValidate ? "préparées par l'agent" : "tout est à jour", toValidate ? "todo" : "")}
      <a class="kpi" href="#/veille" id="kpi-veille"><span class="k-label">${ICON.search}Avis de la veille</span>
        <span class="k-value">…</span><span class="k-note">chargement</span></a>
    </div>
    <div class="dash-grid">
      <div><section class="card"><div class="card-head"><h2>Projets en cours</h2>
          <span class="muted" style="font-size:13px">par échéance</span></div>
        ${open.length ? `<ul class="rows">${projectRows}</ul>`
          : `<p class="card-empty">Aucun projet en cours. <button type="button" class="link" data-new-project>Créer un projet</button></p>`}</section></div>
      <div><section class="card"><div class="card-head"><h2>Prochaines échéances</h2></div>
          <div id="dash-upcoming"><p class="card-empty"><span class="spinner"></span>Chargement…</p></div></section>
        <section class="card"><div class="card-head"><h2>Meilleurs avis de la veille</h2><a href="#/veille">Tout voir →</a></div>
          <div id="dash-veille"><p class="card-empty"><span class="spinner"></span>Chargement…</p></div></section></div>
    </div></div></div>`;
  renderUpcoming();
  renderDashVeille();
}

// Échéances du suivi : en retard ou dans les 30 prochains jours.
async function renderUpcoming() {
  let items;
  try { items = await api("/api/upcoming?days=30"); } catch { items = null; }  // le tableau de bord reste utilisable
  const box = $("#dash-upcoming");
  if (!box) return;
  if (!items) { box.innerHTML = `<p class="card-empty">Échéances indisponibles pour l'instant.</p>`; return; }
  box.innerHTML = items.length ? `<ul class="rows">${items.slice(0, 6).map((t) => `<li>
      <a class="row" href="#/p/${t.project_id}/suivi">${dayBox(t.due_at)}<span class="main">
        <span class="title" style="display:block">${esc(t.label)}</span>
        <span class="sub" style="display:block">${esc(t.project_name)} · ${esc(relativeDay(t.due_at))}</span></span></a></li>`).join("")}</ul>`
    : `<p class="card-empty">Aucune échéance dans les 30 prochains jours. L'agent peut préparer l'échéancier
       d'un dossier depuis l'onglet Suivi.</p>`;
}

async function renderDashVeille() {
  let data;
  try { data = await api("/api/veille"); } catch { data = null; }
  const box = $("#dash-veille"), tile = $("#kpi-veille");
  if (!box || !tile) return;
  const fresh = data ? data.matches.filter((m) => !m.project_id) : [];
  tile.querySelector(".k-value").textContent = data ? fresh.length : "?";
  tile.querySelector(".k-note").textContent = !data ? "indisponible" : data.settings.enabled ? "à examiner" : "veille désactivée";
  if (!data) { box.innerHTML = `<p class="card-empty">Veille indisponible pour l'instant.</p>`; return; }
  if (!data.settings.enabled) {
    box.innerHTML = `<p class="card-empty">La veille est désactivée. <a href="#/veille">Activez-la</a> pour recevoir chaque
      matin les avis qui correspondent à votre entreprise.</p>`;
    return;
  }
  box.innerHTML = fresh.length ? `<ul class="rows">${fresh.slice(0, 4).map((m) => `<li><a class="row" href="#/veille">
      <span class="score ${scoreClass(m.score)}" title="Note sur 100">${m.score ?? "?"}</span><span class="main">
        <span class="title" style="display:block">${esc(m.title)}</span>
        <span class="sub" style="display:block">${esc([m.country, m.buyer, m.deadline && `limite ${new Date(m.deadline).toLocaleDateString("fr-FR")}`].filter(Boolean).join(" · "))}</span></span></a></li>`).join("")}</ul>`
    : `<p class="card-empty">Aucun nouvel avis pour l'instant. La veille repasse chaque matin.</p>`;
}

function renderProject() {
  const p = state.project;
  const statuses = state.meta.statuses[p.role];
  const facts = [
    `<span class="badge role-${p.role} role-fact">${esc(state.meta.roles[p.role])}</span>`,
    p.market_type && `<span>${esc(state.meta.market_types[p.market_type])}</span>`,
    p.reference && `<span>Réf. ${esc(p.reference)}</span>`,
    p.organization && `<span>${p.market_type === "prive" ? "Client" : "Maître d'ouvrage"} : ${esc(p.organization)}</span>`,
    p.deadline && `<span class="due-fact">Date limite : <b>${esc(formatDate(p.deadline))}</b> ${deadlineBadge(p.deadline)}</span>`,
    p.notes && `<span class="note" title="${esc(p.notes)}">${esc(p.notes).replace(/https?:\/\/[^\s<]+/g,
      (url) => `<a href="${url}" target="_blank" rel="noopener">voir l'avis d'origine ↗</a>`)}</span>`,
  ].filter(Boolean).join("");
  // En-tête fixe ; seule la section #tab défile en dessous.
  $("#main").innerHTML = `
    <header class="project-top">
      <div class="title-row">
        ${menuButton()}
        <h1 title="${esc(p.name)}">${esc(p.name)}</h1>
        <select id="status" class="compact" aria-label="Statut">${statuses.map((s) =>
          `<option value="${s}" ${s === p.status ? "selected" : ""}>${esc(STATUS_LABELS[s] || s)}</option>`).join("")}</select>
        <button id="edit-project" class="compact">Modifier</button>
      </div>
      <div class="facts">${facts}</div>
      <nav class="tabs">
        <a href="#/p/${p.id}" class="${state.tab === "fiche" ? "on" : ""}">Fiche</a>
        <a href="#/p/${p.id}/questions" class="${state.tab === "questions" ? "on" : ""}">Questions</a>
        <a href="#/p/${p.id}/suivi" id="tab-suivi" class="${state.tab === "suivi" ? "on" : ""}">${suiviTabLabel(p)}</a>
        ${p.role === "soumissionnaire" ? `<a href="#/p/${p.id}/dossier" class="${state.tab === "dossier" ? "on" : ""}">Dossier</a>` : ""}
        <a href="#/p/${p.id}/documents" class="${state.tab === "documents" ? "on" : ""}">Documents (${state.documents.length})</a>
        <div class="tab-tools" id="tab-tools"></div>
      </nav>
    </header>
    <section id="tab" class="tab-body"></section>`;
  $("#status").addEventListener("change", (e) => updateProject({status: e.target.value}));
  $("#edit-project").addEventListener("click", () => openProjectDialog(p));
  ({documents: renderDocuments, questions: renderQuestions, fiche: renderFiche, suivi: renderSuivi,
    dossier: renderDossier})[state.tab]();
}

async function updateProject(fields) {
  try {
    state.project = await api(`/api/projects/${state.project.id}`, {method: "PATCH", json: fields});
    await loadProjects();
    renderProject();
  } catch (error) { showError(error.message); }
}

async function deleteProject() {
  const p = state.project;
  const message = `Supprimer le projet « ${p.name} » ?\n\nSes ${p.document_count} document(s) et leur index `
    + `seront définitivement supprimés.`;
  if (!confirm(message)) return;
  try {
    await api(`/api/projects/${p.id}`, {method: "DELETE"});
    await loadProjects();
    location.hash = "";
    render();
  } catch (error) { showError(error.message); }
}

// --- Fenêtre créer / modifier ------------------------------------------------
const dialog = $("#project-dialog");
const form = $("#project-form");
let editing = null;

function openProjectDialog(project = null) {
  editing = project;
  form.reset();
  $("#dialog-title").textContent = project ? "Modifier le projet" : "Nouveau projet";
  $("#dialog-submit").textContent = project ? "Enregistrer" : "Créer le projet";
  const role = project?.role || "soumissionnaire";
  $("#role-choice").innerHTML = Object.entries(state.meta.roles).map(([key, label]) => `
    <label><input type="radio" name="role" value="${key}" ${key === role ? "checked" : ""}>
      <span><b>${ROLE_TITLES[key]}</b><span class="muted">${esc(label)}</span></span></label>`).join("");
  fillStatuses(role, project?.status);
  $("#status-field").style.display = project ? "" : "none";
  $("#dialog-delete").hidden = !project;
  if (project) {
    for (const key of ["name", "reference", "organization", "notes"]) form.elements[key].value = project[key] || "";
    form.elements.deadline.value = toLocalInput(project.deadline);
    form.elements.market_type.value = project.market_type || "";
  }
  dialog.showModal();
  form.elements.name.focus();
}
function fillStatuses(role, current) {
  form.elements.status.innerHTML = state.meta.statuses[role].map((s) =>
    `<option value="${s}" ${s === current ? "selected" : ""}>${esc(STATUS_LABELS[s] || s)}</option>`).join("");
}
$("#role-choice").addEventListener("change", (e) => fillStatuses(e.target.value));
$("#dialog-cancel").addEventListener("click", () => dialog.close());
$("#dialog-delete").addEventListener("click", () => { dialog.close(); deleteProject(); });
$("#new-project").addEventListener("click", () => openProjectDialog());

// --- Mon entreprise : le profil que l'agent reçoit dans ses consignes ----------------
$("#open-profile").addEventListener("click", async () => {
  const profileForm = $("#profile-form");
  try {
    const profile = await api("/api/profile");
    for (const key of ["name", "signatory", "description"]) profileForm.elements[key].value = profile[key] || "";
  } catch (error) { return showError(error.message); }
  $("#profile-dialog").showModal();
});
$("#profile-cancel").addEventListener("click", () => $("#profile-dialog").close());
$("#profile-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/profile", {method: "PUT", json: Object.fromEntries(new FormData(e.target))});
    $("#profile-dialog").close();
    showNotice("Profil enregistré : l'agent s'en servira dès la prochaine question.");
  } catch (error) { showError(error.message); }
});

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(form));
  const body = {
    name: data.name.trim(), role: data.role,
    reference: data.reference.trim() || null, organization: data.organization.trim() || null,
    market_type: data.market_type || null,
    notes: data.notes.trim() || null,
    deadline: data.deadline ? new Date(data.deadline).toISOString() : null,
  };
  if (editing) body.status = data.status;
  $("#dialog-submit").disabled = true;
  try {
    const saved = editing
      ? await api(`/api/projects/${editing.id}`, {method: "PATCH", json: body})
      : await api("/api/projects", {method: "POST", json: body});
    dialog.close();
    await loadProjects();
    if (editing) { state.project = saved; renderProject(); }
    else location.hash = `#/p/${saved.id}/documents`;
  } catch (error) { showError(error.message); }
  finally { $("#dialog-submit").disabled = false; }
});

// --- Onglet Documents --------------------------------------------------------
function renderDocuments() {
  const docs = state.documents;
  $("#tab").innerHTML = `<div class="col wide">
    <div id="drop" tabindex="0" role="button">
      <b>Glissez les PDF du dossier ici</b><br>ou cliquez pour les choisir (RC, CPS, BPU, avenants…)
    </div>
    <input id="file" type="file" accept="application/pdf,.pdf" multiple hidden>
    <ul class="uploads" id="uploads"></ul>
    ${docs.length ? `<table class="doc-table">
      <thead><tr><th>Document</th><th>Pages</th><th class="opt-col">Morceaux</th><th class="opt-col">Ajouté le</th><th></th></tr></thead>
      <tbody>${docs.map((d) => `<tr>
        <td class="name">${esc(d.filename)}</td><td>${d.pages}</td><td class="opt-col">${d.chunks}</td>
        <td class="muted opt-col">${esc(new Date(d.created_at).toLocaleDateString("fr-FR"))}</td>
        <td style="white-space:nowrap;text-align:right">
          <a href="/api/documents/${d.id}/file" target="_blank">Ouvrir</a>
          <button class="danger" style="margin-left:8px;padding:3px 8px" data-delete="${d.id}">Supprimer</button></td>
      </tr>`).join("")}</tbody></table>`
    : `<p class="muted" style="margin-top:16px">Aucun document dans ce projet pour l'instant.</p>`}</div>`;
  const drop = $("#drop");
  drop.addEventListener("click", () => $("#file").click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") $("#file").click(); });
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault(); drop.classList.remove("over"); uploadFiles(e.dataTransfer.files);
  });
  $("#file").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });
  $("#tab").addEventListener("click", async (e) => {
    const id = e.target.dataset?.delete;
    if (!id) return;
    const doc = state.documents.find((d) => d.id === Number(id));
    if (!confirm(`Supprimer « ${doc?.filename} » de ce projet ?`)) return;
    try { await api(`/api/documents/${id}`, {method: "DELETE"}); } catch (error) { showError(error.message); }
    await Promise.all([loadProjects(), render()]);
  });
}

// Résultat d'un envoi : un succès s'efface vite, une erreur reste le temps d'être lue.
function finishUpload(line, html, lasting) {
  line.innerHTML = html + `<button class="close" aria-label="Fermer" title="Fermer">✕</button>`;
  const hide = () => { line.classList.add("gone"); setTimeout(() => line.remove(), 400); };
  line.querySelector(".close").onclick = hide;
  setTimeout(hide, lasting ? 15000 : 5000);
}

// Re-dessine le projet sans perdre l'historique des envois affiché dans l'onglet Documents.
function rerenderProject() {
  const lines = [...($("#uploads")?.children || [])];
  renderProject();
  lines.forEach((l) => $("#uploads")?.append(l));
}

async function uploadFiles(files) {
  const projectId = state.project.id;  // fixé au départ, même si on change de projet entre-temps
  let added = 0;
  // Un fichier à la fois : l'OCR et les embeddings sont lents, inutile de surcharger.
  for (const file of files) {
    const line = document.createElement("li");
    line.innerHTML = `<span class="spinner"></span>${esc(file.name)} : lecture et indexation…`;
    $("#uploads")?.prepend(line);
    if (file.size > state.meta.max_upload_mb * 1024 * 1024) {
      finishUpload(line, `<span class="err">✕ ${esc(file.name)} : fichier trop volumineux `
        + `(${state.meta.max_upload_mb} Mo maximum).</span>`, true);
      continue;
    }
    if (file.size === 0) {  // téléchargement interrompu, fichier cloud non synchronisé…
      finishUpload(line, `<span class="err">✕ ${esc(file.name)} : le fichier est vide (0 octet). `
        + `Téléchargez-le de nouveau ou vérifiez qu'il s'ouvre sur votre ordinateur.</span>`, true);
      continue;
    }
    const formData = new FormData();
    formData.append("file", file);
    try {
      const r = await runJob(`/api/projects/${projectId}/documents`, {method: "POST", body: formData}, (job) => {
        line.innerHTML = `<span class="spinner"></span>${esc(file.name)} : ` + (job.status === "running"
          ? "lecture et indexation…" : job.error ? esc(job.error) : "en file d'attente…");
      });
      added += 1;
      finishUpload(line, `<span class="ok">✓</span> ${esc(r.filename)} : ${r.pages} pages`
        + (r.ocr_pages ? ` (${r.ocr_pages} lues par OCR)` : "") + `, ${r.chunks} morceaux`
        + (r.unreadable_pages ? ` <span class="warn">· ⚠ ${r.unreadable_pages} page(s) scannée(s) `
           + `non lue(s) : l'OCR (Tesseract) n'est pas installé.</span>` : ""), r.unreadable_pages > 0);
    } catch (error) {
      finishUpload(line, `<span class="err">✕ ${esc(file.name)} : ${esc(error.message)}</span>`, true);
    }
    await loadProjects();
    if (state.project?.id === projectId) {
      state.documents = await api(`/api/projects/${projectId}/documents`);
      rerenderProject();
    }
  }
  // Nouveaux documents : la fiche de synthèse est refaite automatiquement.
  if (added) {
    const line = document.createElement("li");
    line.innerHTML = `<span class="spinner"></span>Mise à jour de la fiche de synthèse…`;
    $("#uploads")?.prepend(line);
    runFiche(projectId).then(({applied}) => finishUpload(line, `<span class="ok">✓</span> Fiche de synthèse à jour`
        + (applied.length ? ` · ajouté au projet : ${esc(applied.join(", "))}` : "")
        + ` · <a href="#/p/${projectId}">voir la fiche</a>`, false),
      (error) => finishUpload(line, `<span class="err">✕ Fiche : ${esc(error.message)}</span>`, true));
  }
}

// --- Onglet Fiche de synthèse --------------------------------------------------------
// La fiche est une DONNÉE structurée : chaque champ a sa valeur, ses sources [n] et le
// résultat de la vérification. Le code s'en sert (date limite du projet, compte à rebours).
function renderFiche() {
  const projectId = state.project.id;
  if (!state.documents.length) {
    $("#tab").innerHTML = `<div class="col panel empty" style="padding:40px">
      <p>La fiche se remplit à partir des documents de l'appel d'offres.</p>
      <a href="#/p/${projectId}/documents"><button class="primary">Ajouter des PDF</button></a></div>`;
    return;
  }
  $("#tab-tools").innerHTML = `<button id="fiche-regen" type="button" title="Relire les documents et refaire la fiche">↻ Régénérer</button>`;
  $("#fiche-regen").addEventListener("click", () => runFiche(projectId).catch(() => {}));
  $("#tab").innerHTML = `<div class="col wide" id="fiche"><p class="muted"><span class="spinner"></span>Chargement…</p></div>`;
  $("#fiche").addEventListener("click", ficheClick);
  loadFiche(projectId);
}

const onFiche = (projectId) => state.project?.id === projectId && state.tab === "fiche" && $("#fiche");

async function loadFiche(projectId) {
  if (state.ficheJobs[projectId]) return showFicheProgress(projectId);
  try {
    const r = await api(`/api/projects/${projectId}/fiche`);
    if (state.project?.id !== projectId) return;
    state.fiche = r.fiche; state.labels = r.labels;
  } catch (error) {
    if (onFiche(projectId)) $("#fiche").innerHTML = `<div class="error-box">${esc(error.message)}</div>`;
    return;
  }
  if (!onFiche(projectId)) return;
  // Première ouverture : la fiche est générée automatiquement (sauf si elle vient d'échouer).
  if (!state.fiche && !state.ficheErrors[projectId]) return runFiche(projectId).catch(() => {});
  drawFiche();
}

// Lance la génération, ou rejoint celle déjà en cours pour ce projet.
function runFiche(projectId) {
  if (!state.ficheJobs[projectId]) {
    state.ficheJobs[projectId] = (async () => {
      try {
        const r = await runJob(`/api/projects/${projectId}/fiche`, {method: "POST"});
        delete state.ficheErrors[projectId];
        const applied = await autofillProject(projectId, r.fiche);
        if (state.project?.id === projectId) {
          state.fiche = r.fiche; state.labels = r.labels; state.ficheApplied = applied;
        }
        return {applied};
      } catch (error) {
        state.ficheErrors[projectId] = error.message;
        throw error;
      } finally {
        delete state.ficheJobs[projectId];
      }
    })();
  }
  showFicheProgress(projectId);
  return state.ficheJobs[projectId];
}

async function showFicheProgress(projectId) {
  if (!onFiche(projectId)) return;
  $("#fiche").innerHTML = `<div class="panel"><span class="spinner"></span>Lecture du dossier et rédaction de la fiche…
    <span class="elapsed muted"></span>
    <p class="muted" style="margin:8px 0 0;font-size:14px">Le modèle lit le dossier en entier (ou, s'il est très
    volumineux, les passages les plus pertinents), puis Plico vérifie les chiffres et les dates dans les sources citées.
    Compte de quelques secondes à une minute selon la taille du dossier.</p></div>`;
  const started = Date.now();
  const timer = setInterval(() => {
    const el = $("#fiche .elapsed");
    if (el) el.textContent = `${Math.round((Date.now() - started) / 1000)} s`;
  }, 1000);
  try {
    const {applied} = await state.ficheJobs[projectId];
    if (state.project?.id !== projectId) return;
    if (applied.length) {  // l'en-tête du projet a changé (date limite…)
      state.project = await api(`/api/projects/${projectId}`);
      rerenderProject();
    } else if (onFiche(projectId)) drawFiche();
  } catch (error) {
    if (onFiche(projectId)) {
      $("#fiche").innerHTML = `<div class="error-box">${esc(error.message)}
        <div style="margin-top:8px"><button data-act="regen">Réessayer</button></div></div>`;
    }
  } finally {
    clearInterval(timer);
  }
}

// Ce que la fiche peut apporter au projet : uniquement des valeurs citées et sans alerte.
function ficheSuggestions(project, fiche) {
  const f = fiche.fields, out = [];
  const usable = (v) => v && v.status !== "warn" && v.status !== "uncited";
  const sector = f.secteur;
  if (usable(sector) && project.market_type !== sector.valeur) {
    out.push({field: "market_type", label: "type de marché", value: state.meta.market_types[sector.valeur],
              current: project.market_type && state.meta.market_types[project.market_type],
              patch: sector.valeur, empty: !project.market_type});
  }
  const due = f.date_limite;
  if (usable(due) && due.iso) {
    const current = project.deadline ? toLocalInput(project.deadline) : null;
    if (current !== due.iso) {
      out.push({field: "deadline", label: "date limite", value: due.valeur, current: project.deadline && formatDate(project.deadline),
                patch: new Date(due.iso).toISOString(), empty: !current});
    }
  }
  const buyer = (project.market_type || sector?.valeur) === "prive" ? "client" : "maître d'ouvrage";
  for (const [field, key, label] of [["reference", "reference", "référence"],
                                     ["organization", "maitre_ouvrage", buyer]]) {
    const v = f[key];
    const value = field === "reference" ? cleanReference(v?.valeur || "") : v?.valeur?.trim();
    if (usable(v) && (project[field] || "").trim() !== value) {
      out.push({field, label, value, patch: value, empty: !project[field], current: project[field]});
    }
  }
  // « Garder celle du projet » : la proposition ne revient pas tant que la fiche dit la même chose.
  return out.filter((x) => localStorage.getItem(keepKey(project.id, x.field)) !== String(x.value));
}
const keepKey = (projectId, field) => `plico-garder-${projectId}-${field}`;
// « No d'identification du Projet : P511426 » -> « P511426 » : la référence seule, sans son intitulé.
function cleanReference(value) {
  const match = value.match(/:\s*([^:]{2,40})$/);
  return (match && /\d/.test(match[1]) ? match[1] : value).trim();
}

// Champs vides du projet : remplis automatiquement. Champs déjà remplis : seulement proposés.
async function autofillProject(projectId, fiche) {
  const project = await api(`/api/projects/${projectId}`);
  const fill = ficheSuggestions(project, fiche).filter((s) => s.empty);
  if (!fill.length) return [];
  await api(`/api/projects/${projectId}`, {method: "PATCH",
    json: Object.fromEntries(fill.map((s) => [s.field, s.patch]))});
  await loadProjects();
  return fill.map((s) => s.label);
}

function citeLabel(n) {
  const sources = state.fiche?.sources || [];
  const s = sources.find((x) => x.number === n) || sources[n - 1];
  if (!s) return {text: `source ${n}`, title: "Voir la source"};
  const several = new Set(sources.map((x) => x.filename)).size > 1;
  const short = s.filename.replace(/\.[a-z0-9]+$/i, "").slice(0, 14);
  const page = s.page ? `p. ${s.page}` : "source";
  return {text: several ? `${short} · ${page}` : page,
          title: `Source : ${s.filename}${s.page ? `, page ${s.page}` : ""} (cliquer pour lire le passage)`};
}
const cites = (ids) => ids.map((n) => {
  const label = citeLabel(n);
  return `<button class="cite" data-src="${n}" title="${esc(label.title)}">${esc(label.text)}</button>`;
}).join("");

function statusMark(v) {
  if (v.status === "ok") return `<span class="mark ok" title="Chiffres et dates retrouvés dans la source citée">✓</span>`;
  if (v.status === "warn") {
    const details = v.checks.filter((c) => c.status !== "ok").map((c) => `${c.text} : ${FACT_LABELS[c.status](c)}`);
    return `<span class="mark warn" title="${esc(details.join("\n"))}">⚠ à vérifier</span>`;
  }
  if (v.status === "uncited") return `<span class="mark none" title="Aucune source citée pour cette valeur">sans source</span>`;
  return "";
}

// Cartes affichées en premier selon le type de marché ; les autres champs n'apparaissent
// que s'ils ont été trouvés (pas de « Caution provisoire : non trouvé » pour un devis privé).
const KEY_FIELDS = {
  public: ["date_limite", "caution_provisoire", "estimation", "delai_execution",
           "ouverture_plis", "visite_lieux", "procedure", "mode_depot"],
  prive: ["date_limite", "estimation", "delai_execution", "validite_offre",
          "conditions_paiement", "garanties", "mode_depot", "lieu_execution"],
};
const OTHER_FIELDS = ["date_limite", "ouverture_plis", "procedure", "mode_depot", "estimation", "caution_provisoire",
                      "delai_execution", "lieu_execution", "validite_offre", "conditions_paiement", "garanties",
                      "penalites", "visite_lieux"];

const ficheType = (fiche) => state.project.market_type || fiche.fields.secteur?.valeur || "public";

function keyCard(key, L, big = false) {
  const f = state.fiche.fields, v = f[key] ?? null, lots = f.lots || [];
  let body;
  if (v) {
    const due = key === "date_limite" && v.iso ? deadlineBadge(new Date(v.iso).toISOString()) : "";
    body = `<div class="kv">${esc(v.valeur)}</div><div class="kmeta">${due}${cites(v.sources)}${statusMark(v)}</div>`;
  } else if (["estimation", "caution_provisoire"].includes(key) && lots.some((lot) => lot[key])) {
    body = `<div class="kv">Par lot <span class="muted" style="font-weight:400">(voir ci-dessous)</span></div>`;
  } else {
    body = `<div class="kv">Non trouvé dans les documents</div>`;
  }
  const missing = !v && body.includes("Non trouvé");
  return `<div class="kcard ${big ? "big" : ""} ${missing ? "missing" : ""}">
    <div class="klabel">${esc(L[key])}</div>${body}</div>`;
}

function itemList(items) {
  return `<ul class="items">${items.map((i) => `<li>${esc(i.texte)} ${cites(i.sources)}${statusMark(i)}</li>`).join("")}</ul>`;
}

function drawFiche() {
  const fiche = state.fiche, f = fiche.fields, type = ficheType(fiche), L = state.labels[type];
  const applied = state.ficheApplied || [];
  state.ficheApplied = null;
  const proposals = ficheSuggestions(state.project, fiche).filter((s) => !s.empty);
  const hasValue = (key) => f[key] || (["estimation", "caution_provisoire"].includes(key) && (f.lots || []).some((lot) => lot[key]));
  const keys = KEY_FIELDS[type].filter(hasValue);
  const missingKeys = KEY_FIELDS[type].filter((key) => !hasValue(key));
  const extras = OTHER_FIELDS.filter((key) => !KEY_FIELDS[type].includes(key) && f[key]);
  // Avis général de passation des marchés (ou de pré-information) : il annonce des marchés à venir,
  // sans date limite ni caution. Sans cette explication, la fiche paraît simplement vide.
  const announce = /avis g[ée]n[ée]ral|plan de passation|pr[ée]-?information|general procurement notice/i
    .test(`${f.procedure?.valeur || ""} ${f.objet?.valeur || ""}`);
  const identKeys = ["objet", "maitre_ouvrage", "reference", ...(f.contact ? ["contact"] : [])];
  const ident = identKeys.map((key) => `<div class="ident-row">
      <div class="l">${esc(L[key])}</div>
      <div>${f[key] ? `${esc(f[key].valeur)} ${cites(f[key].sources)}${statusMark(f[key])}`
                    : `<span class="muted">Non trouvé dans les documents</span>`}</div></div>`).join("");
  const lots = f.lots || [];
  const hasQuantity = lots.some((lot) => lot.quantite);
  const lotTable = lots.length ? `<section class="fiche-section"><h3>${esc(L.lots)} (${lots.length})</h3>
    <table class="doc-table" style="margin-top:0"><thead><tr><th>N°</th><th>Intitulé</th>
      ${hasQuantity ? "<th>Quantité</th>" : ""}<th>Estimation</th><th>${esc(L.caution_provisoire)}</th><th></th></tr></thead>
    <tbody>${lots.map((lot) => `<tr><td>${esc(lot.numero)}</td><td class="name">${esc(lot.intitule)}</td>
      ${hasQuantity ? `<td>${esc(lot.quantite || "-")}</td>` : ""}
      <td>${esc(lot.estimation || "-")}</td><td>${esc(lot.caution_provisoire || "-")}</td>
      <td style="white-space:nowrap">${cites(lot.sources)}${statusMark(lot)}</td></tr>`).join("")}</tbody></table></section>` : "";
  const list = (key) => `<section class="panel fiche-section"><h3>${esc(L[key])}</h3>
    ${(f[key] || []).length ? itemList(f[key]) : `<p class="muted" style="margin:0">Non trouvé dans les documents.</p>`}</section>`;
  const attention = f.points_attention || [];
  const documentCount = fiche.document_ids.length;
  // Lecture intégrale : tout le dossier a été lu. Sinon (dossier trop gros pour le modèle),
  // seuls les passages les plus pertinents l'ont été : « Non trouvé » n'est pas une preuve.
  const fullRead = fiche.method === "integrale";
  const read = fiche.passages_read ?? fiche.sources.length;
  $("#fiche").innerHTML = `
    ${fullRead ? "" : `<div class="notice">Dossier trop volumineux pour être lu en entier par le modèle :
      la fiche s'appuie sur les ${read} passages les plus pertinents. « Non trouvé » ne prouve pas
      l'absence ; pose la question dans l'onglet Questions pour vérifier.</div>`}
    ${fiche.stale ? `<div class="notice warn">Des documents ont été ajoutés ou retirés depuis cette fiche.
      <button data-act="regen">Mettre à jour la fiche</button></div>` : ""}
    ${applied.length ? `<div class="notice ok">✓ Ajouté au projet depuis la fiche : ${esc(applied.join(", "))}.</div>` : ""}
    ${announce ? `<div class="notice"><b>Ce document est un avis général de passation des marchés.</b> Il annonce les
      marchés que l'organisme prévoit de lancer : il n'a pas encore de date limite, de caution ni de dossier de
      consultation. Quand l'appel d'offres sera publié, importez son dossier dans ce projet et régénérez la fiche.</div>` : ""}
    ${proposals.map((s) => `<div class="notice suggestion"><div><b>${esc(s.label[0].toUpperCase() + s.label.slice(1))}</b> :
      la fiche a trouvé « ${esc(s.value)} »${s.current ? `, le projet indique « ${esc(s.current)} »` : ""}.</div>
      <div class="suggestion-actions"><button data-apply="${s.field}">Utiliser la valeur de la fiche</button>
      <button data-keep="${s.field}">Garder ${s.current ? "celle du projet" : "le champ vide"}</button></div></div>`).join("")}
    ${keys.length || extras.length ? `<section class="fiche-key">
      ${keys.map((key, i) => keyCard(key, L, i === 0)).join("")}${extras.map((key) => keyCard(key, L)).join("")}
    </section>` : ""}
    ${missingKeys.length ? `<p class="missing-line">Non trouvé dans les documents : ${missingKeys.map((key) => esc(L[key])).join(", ")}.
      ${fullRead ? "" : "Posez la question dans l'onglet Questions pour vérifier."}</p>` : ""}
    <section class="panel fiche-section">${ident}</section>
    ${lotTable}
    <div class="two-cols">${list("pieces_exigees")}${list("criteres")}</div>
    ${attention.length ? `<section class="panel attention fiche-section"><h3>⚠ ${esc(L.points_attention)}</h3>
      ${itemList(attention)}</section>` : ""}
    <details class="sources fiche-foot">
      <summary><span class="label">${esc(state.meta.market_types[type])} · générée le ${esc(formatDate(fiche.generated_at))}
        à partir de ${documentCount} document${documentCount > 1 ? "s" : ""} ·
        ${fullRead ? `lecture intégrale (${read} passages)` : `${read} passages les plus pertinents`}
        · voir les ${fiche.sources.length} passages cités</span></summary>
      ${fiche.sources.map((s, i) => sourceCard(s, s.number ?? i + 1, true)).join("")}
    </details>`;
}

async function ficheClick(e) {
  const projectId = state.project.id;
  if (e.target.dataset.act === "regen") return runFiche(projectId).catch(() => {});
  if (e.target.dataset.keep) {
    const kept = ficheSuggestions(state.project, state.fiche).find((x) => x.field === e.target.dataset.keep);
    if (kept) localStorage.setItem(keepKey(state.project.id, kept.field), String(kept.value));
    return drawFiche();
  }
  const field = e.target.dataset.apply;
  if (field) {
    const s = ficheSuggestions(state.project, state.fiche).find((x) => x.field === field);
    try {
      state.project = await api(`/api/projects/${projectId}`, {method: "PATCH", json: {[field]: s.patch}});
      await loadProjects();
      rerenderProject();
    } catch (error) { showError(error.message); }
    return;
  }
  // Pastille [n] : déplie les passages et montre celui qui est cité.
  const n = e.target.dataset?.src;
  const card = n && $(`#fiche [data-card="${n}"]`);
  if (!card) return;
  card.closest("details").open = true;
  card.scrollIntoView({behavior: "smooth", block: "center"});
  card.classList.add("flash");
  setTimeout(() => card.classList.remove("flash"), 1200);
}

// --- Onglet Questions : une conversation ----------------------------------------
// Chaque question est envoyée avec l'identifiant de la conversation : le serveur relit
// l'historique et reformule la question si elle y fait référence (« et pour le lot 2 ? »).
function renderQuestions() {
  const docs = state.documents;
  if (!docs.length) {
    $("#tab").innerHTML = `<div class="col panel empty" style="padding:40px">
      <p>Ajoutez d'abord les documents de l'appel d'offres.</p>
      <a href="#/p/${state.project.id}/documents"><button class="primary">Ajouter des PDF</button></a></div>`;
    return;
  }
  // Choix de la conversation : sur la ligne des onglets, pour ne pas ajouter de rangée.
  $("#tab-tools").innerHTML = `
    <select id="conv-select" aria-label="Conversation"></select>
    <button id="conv-new" type="button" title="Nouvelle conversation">+<span class="wide-only"> Nouvelle</span></button>
    <button id="conv-delete" type="button" class="danger" title="Supprimer cette conversation"><span class="wide-only">Supprimer</span><span class="narrow-only">🗑</span></button>`;
  $("#tab").classList.add("chat");
  $("#tab").innerHTML = `
    <div class="thread-scroll">
      <div id="thread" class="thread col"><p class="muted"><span class="spinner"></span>Chargement…</p></div>
    </div>
    <div class="composer"><div class="col">
      <div class="input-row">
        <textarea id="question" rows="1" placeholder="Posez une question sur le dossier…"></textarea>
        <button type="button" class="narrow-only" id="opts" aria-label="Options" title="Options">⚙</button>
        <button id="go" class="primary" aria-label="Envoyer"><span class="wide-only">Envoyer</span><span class="narrow-only">➤</span></button>
      </div>
      <div class="options">
        <div class="seg" role="group" aria-label="Mode">
          <button type="button" data-mode="agent" class="${state.mode === "agent" ? "on" : ""}"
            title="L'IA mène sa propre recherche (plusieurs recherches, lecture de pages, calculs) et montre chaque étape">Agent</button>
          <button type="button" data-mode="ask" class="${state.mode === "ask" ? "on" : ""}"
            title="Une seule recherche, puis une réponse sourcée : plus rapide">Réponse rapide</button>
          <button type="button" data-mode="search" class="${state.mode === "search" ? "on" : ""}"
            title="Recherche sans IA : chaque question est prise telle quelle">Passages seuls</button>
        </div>
        <label>Dans
          <select id="doc-filter"><option value="">tous les documents (${docs.length})</option>
            ${docs.map((d) => `<option value="${d.id}" ${d.id === state.docFilter ? "selected" : ""}>${esc(d.filename)}</option>`).join("")}
          </select></label>
        <label>Passages
          <select id="k"><option>5</option><option selected>8</option><option>12</option><option>20</option></select></label>
        <span class="hint">Entrée : envoyer · Maj+Entrée : nouvelle ligne</span>
      </div>
    </div></div>`;
  $("#tab").querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => {
    state.mode = b.dataset.mode;
    $("#tab").querySelectorAll(".seg button").forEach((x) => x.classList.toggle("on", x === b));
  }));
  $("#doc-filter").addEventListener("change", (e) => { state.docFilter = e.target.value ? Number(e.target.value) : null; });
  $("#go").addEventListener("click", () => send());
  $("#question").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  $("#question").addEventListener("input", (e) => autoGrow(e.target));
  $("#opts").addEventListener("click", () => $(".composer").classList.toggle("show-options"));
  $("#conv-select").addEventListener("change", (e) => {
    state.conversationId = e.target.value ? Number(e.target.value) : null;
    loadConversation();
  });
  $("#conv-new").addEventListener("click", () => {
    state.conversationId = null; state.messages = [];
    renderConversationBar(); renderThread(); $("#question").focus();
  });
  $("#conv-delete").addEventListener("click", async () => {
    if (!confirm("Supprimer cette conversation ?")) return;
    try { await api(`/api/conversations/${state.conversationId}`, {method: "DELETE"}); }
    catch (error) { return showError(error.message); }
    state.conversationId = undefined;
    loadConversation();
  });
  // Pastilles [n] : chaque réponse a ses propres sources, on cherche dans le même échange.
  $("#thread").addEventListener("click", (e) => {
    const n = e.target.dataset?.src;
    const card = n && e.target.closest(".turn")?.querySelector(`[data-card="${n}"]`);
    if (!card) return;
    for (let d = card.closest("details"); d; d = d.parentElement.closest("details")) d.open = true;
    card.scrollIntoView({behavior: "smooth", block: "center"});
    card.classList.add("flash");
    setTimeout(() => card.classList.remove("flash"), 1200);
  });
  loadConversation().then(() => {
    // Demande préparée ailleurs (bouton « Préparer avec l'agent » de l'onglet Suivi).
    if (state.pendingQuestion && $("#question")) {
      const question = state.pendingQuestion;
      state.pendingQuestion = null;
      send(question);
    }
  });
  $("#question").focus();
}

function autoGrow(textarea) {
  textarea.style.height = "auto";
  textarea.style.height = `${Math.min(textarea.scrollHeight + 2, 180)}px`;
}

async function loadConversation() {
  const projectId = state.project.id;
  try {
    state.conversations = await api(`/api/projects/${projectId}/conversations`);
    if (state.conversationId === undefined) state.conversationId = state.conversations[0]?.id ?? null;
    if (!state.conversations.some((c) => c.id === state.conversationId)) state.conversationId = null;
    state.messages = state.conversationId
      ? (await api(`/api/conversations/${state.conversationId}`)).messages : [];
    // Les réponses gardent la proposition telle que faite ; son statut actuel vient du serveur.
    if (state.messages.some((m) => m.payload?.proposals?.length)) {
      (await api(`/api/projects/${projectId}/proposals`)).forEach((p) => { state.proposals[p.id] = p; });
    }
  } catch (error) {
    showError(error.message);
    state.messages = [];
  }
  if (state.project?.id !== projectId || !$("#thread")) return;  // on a changé de page entre-temps
  renderConversationBar();
  renderThread();
}

function renderConversationBar() {
  const options = state.conversations.map((c) => `<option value="${c.id}" ${c.id === state.conversationId ? "selected" : ""}>`
    + `${esc(c.title)} · ${c.question_count} question${c.question_count > 1 ? "s" : ""}</option>`);
  if (!state.conversationId) options.unshift(`<option value="" selected>Nouvelle conversation</option>`);
  $("#conv-select").innerHTML = options.join("");
  $("#conv-delete").hidden = !state.conversationId;
}

function renderThread() {
  const thread = $("#thread");
  if (!state.messages.length) {
    thread.innerHTML = `<div class="panel">
      <p style="margin-top:0">Posez une question sur le dossier. En mode <b>Agent</b>, l'assistant mène lui-même
      ses recherches (plusieurs si besoin, lecture de pages, calculs) et montre chaque étape. Il garde le fil
      de la conversation : vous pouvez enchaîner avec « et pour le lot 2 ? » ou « détaille le deuxième point ».</p>
      <div class="examples">${examplesFor(state.project).map((q) =>
        `<button type="button">${esc(q)}</button>`).join("")}</div></div>`;
    thread.querySelectorAll(".examples button").forEach((b) => b.addEventListener("click", () => send(b.textContent)));
    return;
  }
  const last = state.messages.length - 2;
  let html = "";
  for (let i = 0; i < state.messages.length; i += 2) {  // toujours par paires question / réponse
    const question = state.messages[i].content;
    html += `<section class="turn"><div class="bubble">${esc(question)}</div>`
      + replyHtml(question, state.messages[i + 1]?.payload || {}, i === last) + `</section>`;
  }
  thread.innerHTML = html;
  thread.lastElementChild.scrollIntoView({block: "start"});
}

function replyHtml(question, r, open) {
  const understood = r.standalone && r.standalone !== question
    ? `<div class="understood">Compris comme : « ${esc(r.standalone)} »</div>` : "";
  if (r.mode === "agent") return renderAgentSteps(r.steps || []) + renderAsk(r) + (r.proposals || []).map(proposalCard).join("");
  return understood + (r.mode === "search" ? renderSearch(r, open) : renderAsk(r));
}

// --- Étapes de l'agent ---------------------------------------------------------
function stepItem(s) {
  if (s.type === "note") return `<li class="note"><span class="icon">…</span>${esc(s.text)}</li>`;
  const icon = s.status === "running" ? `<span class="spinner"></span>` : s.status === "error" ? "✕" : "✓";
  return `<li class="${s.status}"><span class="icon">${icon}</span><span>${esc(s.label)}</span>`
    + (s.summary ? `<span class="result">${esc(s.summary)}</span>` : "") + `</li>`;
}

function renderAgentSteps(steps) {
  if (!steps.length) return `<div class="understood">Réponse donnée sans consulter le dossier.</div>`;
  const count = (tool) => steps.filter((s) => s.tool === tool).length;
  const plural = (n, one, many) => n ? `${n} ${n > 1 ? many : one}` : "";
  const parts = [plural(count("rechercher"), "recherche", "recherches"), plural(count("lire_page"), "page lue", "pages lues"),
                 plural(count("consulter_fiche"), "lecture de la fiche", "lectures de la fiche"),
                 plural(count("calculer") + count("compter_jours"), "calcul", "calculs"),
                 plural(count("proposer_taches"), "proposition", "propositions"),
                 plural(count("proposer_document"), "rédaction", "rédactions"),
                 plural(count("proposer_go_no_go"), "analyse go / no-go", "analyses go / no-go")].filter(Boolean);
  return `<details class="agent-box"><summary>Démarche de l'agent : ${parts.join(" · ") || `${steps.length} étapes`}</summary>
    <ol class="agent-steps">${steps.map(stepItem).join("")}</ol></details>`;
}

// --- Actions : l'agent propose, l'utilisateur valide -----------------------------
// Une proposition s'affiche sous la réponse de l'agent et dans l'onglet Suivi. Rien n'est
// ajouté au suivi avant le clic « Ajouter » : c'est la validation humaine.
const KIND_SHORT = {piece: "Pièce", echeance: "Échéance", tache: "Tâche"};
const MARKS = {
  ok: ["ok", "✓", () => "Date ou chiffre vérifié dans le passage cité"],
  warn: ["warn", "⚠", (it) => `À vérifier : ${it.problems.join(", ")} introuvable dans le passage cité`],
  uncited: ["uncited", "?", () => "Sans source : l'agent n'a cité aucun passage"],
};

function sourceLinks(sources) {
  return (sources || []).map((s) => s.document_id
    ? `<a class="item-src" href="/api/documents/${s.document_id}/file#page=${s.page}" target="_blank"
         title="${esc(s.content)}">${esc(s.filename)} p. ${s.page} ↗</a>`
    : `<span class="item-src" title="${esc(s.content)}">${esc(s.filename)}</span>`).join(" ");
}

function itemMark(item) {
  const mark = MARKS[item.status];
  return mark ? `<span class="mark ${mark[0]}" title="${esc(mark[2](item))}">${mark[1]}</span>` : "";
}

// Trois sortes de propositions, une même règle : rien n'est appliqué avant votre clic.
function proposalCard(snapshot) {
  const p = state.proposals[snapshot.id] || snapshot;  // statut à jour s'il est connu
  const status = p.status || "en_attente", pending = status === "en_attente";
  const kind = p.kind || "taches";
  const body = kind === "document" ? documentProposal(p, pending, status)
    : kind === "go_no_go" ? goNoGoProposal(p, pending, status) : tasksProposal(p, pending, status);
  const subtitle = !pending ? "" : {document: " : rien n'est enregistré avant votre relecture",
                                    go_no_go: " : c'est vous qui décidez"}[kind] || " : rien n'est ajouté sans votre accord";
  return `<div class="proposal ${status}" data-proposal="${p.id}" data-kind="${kind}">
    <div class="proposal-head"><b>${pending ? "À valider : " : ""}${esc(p.title)}</b>
      <span class="muted">Proposé par l'agent${subtitle}</span></div>
    ${body.html}<div class="proposal-actions">${body.footer}</div></div>`;
}

const suiviLink = (p) => `<a href="#/p/${p.project_id ?? state.project?.id}/suivi">Voir le suivi</a>`;

function tasksProposal(p, pending, status) {
  const kept = (i) => pending || status === "validee" && (p.accepted || []).includes(i);
  const items = p.items.map((it, i) => `<li><label>
      <input type="checkbox" data-item="${i}" ${kept(i) ? "checked" : ""} ${pending ? "" : "disabled"}>
      <span class="badge kind-${it.kind}">${KIND_SHORT[it.kind]}</span>
      <span class="item-label">${esc(it.label)}</span>
      ${it.due_at ? `<span class="item-due">${esc(formatDue(it.due_at))}</span>` : ""}
      ${itemMark(it)} ${sourceLinks(it.sources)}</label></li>`).join("");
  const footer = pending
    ? `<button class="primary" data-accept="${p.id}">Ajouter au suivi (<span class="n">${p.items.length}</span>)</button>
       <button data-reject="${p.id}">Refuser</button>
       <span class="muted">Décochez ce que vous ne voulez pas garder.</span>`
    : status === "validee" ? `<span class="ok">✓ Validée : ${(p.accepted || []).length} élément(s) retenu(s)</span> ${suiviLink(p)}`
    : `<span class="muted">✕ Refusée : rien n'a été ajouté</span>`;
  return {html: `<ul>${items}</ul>`, footer};
}

function documentProposal(p, pending, status) {
  const it = p.items[0], checks = it.checks || [];
  const problems = checks.filter((c) => c.status === "missing" || c.status === "other");  // une phrase sans [n] n'est pas une erreur dans un courrier
  const verified = checks.filter((c) => c.status === "ok").length;
  const info = [
    verified && `✓ ${verified} chiffre(s) et date(s) vérifié(s) dans la source`,
    problems.length && `⚠ à vérifier : ${problems.map((c) => c.text).join(", ")}`,
    it.placeholders && `${it.placeholders} champ(s) [à compléter] à remplir`,
  ].filter(Boolean).join(" · ");
  const sources = it.sources.length ? `<details class="sources"><summary><span class="label">Passages cités : ${it.sources.length}</span></summary>
      ${it.sources.map((s) => sourceCard(s, s.number, true)).join("")}</details>` : "";
  const type = state.meta.document_types[it.doc_type] || "Document";
  if (pending) return {
    html: `<p class="doc-type muted">${esc(type)}</p>
      <input class="doc-title" value="${esc(it.title)}" maxlength="200" aria-label="Titre">
      <textarea class="doc-content" rows="16" aria-label="Texte du document">${esc(it.content)}</textarea>
      ${info ? `<div class="doc-info">${esc(info)}</div>` : ""}${sources}`,
    footer: `<button class="primary" data-accept="${p.id}">Enregistrer le document</button>
      <button data-reject="${p.id}">Refuser</button>
      <span class="muted">Corrigez le texte si besoin : c'est votre version qui est enregistrée. Les [n] sont retirés à l'export.</span>`,
  };
  const outcome = p.outcome || {};
  return {
    html: `<p class="doc-type muted">${esc(type)} · ${esc(it.content.slice(0, 160))}…</p>`,
    footer: status === "validee"
      ? `<span class="ok">✓ Enregistré${outcome.edited ? " avec vos corrections" : ""}</span>
         ${outcome.draft_id ? `<a href="/api/drafts/${outcome.draft_id}/docx">Télécharger en Word ↓</a>` : ""} ${suiviLink(p)}`
      : `<span class="muted">✕ Refusé : rien n'a été enregistré</span>`,
  };
}

function goNoGoProposal(p, pending, status) {
  const it = p.items[0], E = state.meta.evaluations, R = state.meta.recommendations;
  const rows = it.criteria.map((c) => `<tr>
      <td><b>${esc(c.criterion)}</b></td>
      <td>${esc(c.requirement || "-")} ${itemMark(c)} ${sourceLinks(c.sources)}</td>
      <td><span class="badge eval-${c.evaluation}">${esc(E[c.evaluation])}</span></td>
      <td class="muted">${esc(c.comment)}</td></tr>`).join("");
  const count = (e) => it.criteria.filter((c) => c.evaluation === e).length;
  const tally = Object.keys(E).filter(count).map((e) => `${count(e)} ${E[e].toLowerCase()}`).join(" · ");
  const html = `<div class="reco reco-${it.recommendation}">Avis de l'agent : <b>${esc(R[it.recommendation])}</b>
      <span class="muted">(${esc(tally)})</span>${it.summary ? `<br>${esc(it.summary)}` : ""}</div>
    <div class="table-scroll"><table class="gonogo"><thead><tr><th>Critère</th><th>Exigence du dossier</th>
      <th>Appréciation</th><th>Commentaire</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  const outcome = p.outcome || {};
  const footer = pending
    ? `<input class="decision-note" maxlength="1000" placeholder="Votre raison (facultative)">
       <button class="primary" data-accept="${p.id}" data-decision="go">Go : je réponds</button>
       <button class="danger" data-accept="${p.id}" data-decision="no_go">No-go : je ne réponds pas</button>
       <button data-reject="${p.id}">Ignorer</button>`
    : status === "validee"
      ? `<span class="${outcome.decision === "go" ? "ok" : "err"}"><b>Votre décision : ${outcome.decision === "go" ? "Go, je réponds" : "No-go, je ne réponds pas"}</b></span>
         <span class="muted">${outcome.followed_recommendation ? "conforme à l'avis de l'agent" : "différente de l'avis de l'agent"}${outcome.note ? ` : « ${esc(outcome.note)} »` : ""}</span>`
      : `<span class="muted">Analyse ignorée : aucune décision prise</span>`;
  return {html, footer};
}

// Un seul gestionnaire pour toutes les cartes (réponses de l'agent comme onglet Suivi).
document.addEventListener("change", (e) => {
  const card = e.target.closest?.(".proposal");
  if (!card || !e.target.dataset.item) return;
  const n = card.querySelectorAll("input[data-item]:checked").length;
  card.querySelector(".n").textContent = n;
  card.querySelector("[data-accept]").disabled = n === 0;
});
document.addEventListener("click", async (e) => {
  const button = e.target.closest?.("[data-accept], [data-reject]");
  if (!button) return;
  const card = button.closest(".proposal"), id = Number(card.dataset.proposal), kind = card.dataset.kind;
  const accept = Boolean(button.dataset.accept), decision = button.dataset.decision;
  let body;  // ce que l'utilisateur a choisi ou corrigé
  if (accept && kind === "document") {
    body = {title: card.querySelector(".doc-title").value, content: card.querySelector(".doc-content").value};
  } else if (accept && kind === "go_no_go") {
    if (decision === "no_go" && !confirm("No-go : le projet passera au statut « Abandonné ». Confirmer ?")) return;
    body = {decision, note: card.querySelector(".decision-note").value.trim() || null};
  } else if (accept) {
    body = {items: [...card.querySelectorAll("input[data-item]:checked")].map((c) => Number(c.dataset.item))};
  }
  card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  try {
    const result = await api(`/api/proposals/${id}/${accept ? "accept" : "reject"}`, {method: "POST", json: body});
    state.proposals[id] = result.proposal;
    if (accept) showNotice(kind === "document" ? "Document enregistré : il est dans l'onglet Suivi."
      : kind === "go_no_go" ? (decision === "go" ? "Décision enregistrée : Go." : "Décision enregistrée : No-go, projet abandonné.")
      : `${result.added} élément(s) ajouté(s) au suivi`
        + (result.duplicates.length ? ` (${result.duplicates.length} déjà présent(s), ignoré(s))` : ""));
    await refreshProjectCounts();
    if (decision === "no_go") renderProject();  // le statut du projet a changé
    else if (state.tab === "suivi") renderSuivi();
    else document.querySelectorAll(`.proposal[data-proposal="${id}"]`).forEach((c) => { c.outerHTML = proposalCard({id}); });
  } catch (error) {
    showError(error.message);
    card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
  }
});

// Compteurs (onglet Suivi, liste des projets) après une validation ou une tâche cochée.
async function refreshProjectCounts() {
  if (!state.project) return;
  try {
    state.project = await api(`/api/projects/${state.project.id}`);
    await loadProjects();
    const tab = $("#tab-suivi");
    if (tab) tab.innerHTML = suiviTabLabel(state.project);
  } catch (error) { showError(error.message); }
}

function suiviTabLabel(p) {
  return "Suivi" + (p.pending_proposals ? `<span class="tab-count alert" title="Propositions à valider">${p.pending_proposals}</span>`
    : p.open_tasks ? `<span class="tab-count" title="Restant à faire">${p.open_tasks}</span>` : "");
}

function dueBadge(iso, done) {
  if (!iso || done) return "";
  return new Date(iso) < new Date() ? `<span class="badge late">en retard</span>` : deadlineBadge(iso);
}

// --- Onglet Suivi : échéancier, pièces à fournir, tâches ---------------------------
// Demandes toutes prêtes à l'agent, depuis l'onglet Suivi : il propose, vous validez.
const AGENT_REQUESTS = {
  checklist: "Prépare la checklist des pièces à fournir et l'échéancier du dossier (date limite de dépôt, "
    + "visite des lieux, date limite des questions…), puis propose de les ajouter au suivi.",
  go_no_go: "Analyse ce dossier pour m'aider à décider si je dois y répondre : propose une grille go / no-go "
    + "(délai, capacités exigées, caution et garanties, pénalités, paiement, critères d'attribution, risques).",
  demande_eclaircissements: "Rédige une demande d'éclaircissements à l'acheteur sur les points obscurs, "
    + "incomplets ou contradictoires du dossier, une question numérotée par point avec l'article concerné.",
  lettre_accompagnement: "Rédige le courrier d'accompagnement de notre offre pour ce dossier.",
  memoire_technique: "Rédige la trame du mémoire technique attendu par ce dossier : plan numéroté, et pour chaque "
    + "partie ce qu'il faut y mettre, avec les exigences du dossier citées.",
  reponse_candidats: "Rédige un modèle de réponse aux questions des candidats, qui rappelle les dispositions "
    + "du dossier (dates, pièces, critères) en citant les articles.",
  avis_rectificatif: "Rédige un avis rectificatif de ce dossier : pour chaque point à modifier, l'article, "
    + "la rédaction actuelle et la nouvelle rédaction (laisse [à compléter] pour les nouvelles valeurs).",
  demande_complements: "Rédige une demande de compléments à un candidat : les pièces manquantes ou à "
    + "régulariser, chacune avec l'exigence du dossier, et le délai pour répondre.",
  lettre_notification: "Rédige la lettre de notification du marché à l'attributaire, à partir du dossier "
    + "(et des offres et du rapport d'analyse s'ils sont dans le projet).",
  lettre_rejet: "Rédige la lettre aux candidats non retenus, à partir du dossier (et des offres et du "
    + "rapport d'analyse s'ils sont dans le projet), avec les motifs et les voies de recours.",
  courrier: "Rédige un courrier au sujet de ce dossier. Objet du courrier : ",
};
const DOCS_BY_ROLE = {
  soumissionnaire: ["demande_eclaircissements", "lettre_accompagnement", "memoire_technique", "courrier"],
  acheteur: ["reponse_candidats", "avis_rectificatif", "demande_complements", "lettre_notification",
             "lettre_rejet", "courrier"],
};

function askAgent(question) {
  state.mode = "agent";
  state.conversationId = null; state.messages = [];
  state.pendingQuestion = question;  // envoyée dès que l'onglet Questions est prêt
  location.hash = `#/p/${state.project.id}/questions`;
}

async function renderSuivi() {
  const projectId = state.project.id, role = state.project.role;
  if (!$("#tab .suivi")) $("#tab").innerHTML = `<div class="col"><p class="muted"><span class="spinner"></span>Chargement…</p></div>`;
  let tasks, proposals, drafts, decision;
  try {
    [tasks, proposals, drafts, decision] = await Promise.all([
      api(`/api/projects/${projectId}/tasks`), api(`/api/projects/${projectId}/proposals`),
      api(`/api/projects/${projectId}/drafts`), api(`/api/projects/${projectId}/decision`)]);
  } catch (error) {
    $("#tab").innerHTML = `<div class="col"><div class="error-box">${esc(error.message)}</div></div>`;
    return;
  }
  if (state.project?.id !== projectId || state.tab !== "suivi") return;
  proposals.forEach((p) => { state.proposals[p.id] = p; });
  const pending = proposals.filter((p) => p.status === "en_attente");
  const done = tasks.filter((t) => t.done).length;
  const row = (t) => `<li class="${t.done ? "done" : ""}">
      <input type="checkbox" data-done="${t.id}" ${t.done ? "checked" : ""} aria-label="Fait">
      <span class="item-label">${esc(t.label)}</span>
      ${t.due_at ? `<span class="item-due">${esc(formatDue(t.due_at))}</span> ${dueBadge(t.due_at, t.done)}` : ""}
      ${sourceLinks(t.sources)}
      <button class="remove" data-remove="${t.id}" title="Supprimer" aria-label="Supprimer">✕</button></li>`;
  const section = (kind, title, hint) => {
    const list = tasks.filter((t) => t.kind === kind);
    if (!list.length) return "";
    return `<section class="suivi-section"><h3>${title}
      <span class="muted">${list.filter((t) => t.done).length}/${list.length} · ${hint}</span></h3>
      <ul class="task-list">${list.map(row).join("")}</ul></section>`;
  };
  const draftRow = (d) => `<li data-draft="${d.id}">
      <span class="item-label"><b>${esc(d.title)}</b>
        <span class="muted"> · ${esc(state.meta.document_types[d.doc_type] || "Document")} · ${esc(formatDate(d.updated_at))}</span></span>
      <a href="/api/drafts/${d.id}/docx">Word ↓</a>
      <button class="compact" data-edit-draft="${d.id}">Modifier</button>
      <button class="remove" data-delete-draft="${d.id}" title="Supprimer" aria-label="Supprimer">✕</button></li>`;
  const decided = decision?.outcome;
  const docChoices = DOCS_BY_ROLE[role] || [];
  $("#tab").innerHTML = `<div class="col suivi">
    ${pending.map((p) => proposalCard(p)).join("")}
    <div class="panel" style="margin-top:${pending.length ? 16 : 0}px">
      ${decided ? `<p style="margin-top:0" class="${decided.decision === "go" ? "ok" : "err"}"><b>Décision : `
        + `${decided.decision === "go" ? "Go, je réponds" : "No-go, je ne réponds pas"}</b>
        <span class="muted">le ${esc(formatDate(decision.decided_at))}${decided.note ? ` : « ${esc(decided.note)} »` : ""}</span></p>` : ""}
      ${tasks.length ? `<h2>Suivi du projet · ${done}/${tasks.length} fait</h2>
        <div class="progress"><span style="width:${Math.round(100 * done / tasks.length)}%"></span></div>
        ${section("echeance", "Échéancier", "par date")}
        ${section("piece", "Pièces à fournir", "cochez ce qui est prêt")}
        ${section("tache", "Autres tâches", "à faire")}`
      : `<p style="margin-top:0">Le suivi est vide. L'agent peut lire le dossier et vous <b>proposer</b> la checklist
           des pièces et l'échéancier ; vous choisissez ensuite ce que vous gardez.</p>`}
      ${drafts.length ? `<section class="suivi-section"><h3>Documents rédigés <span class="muted">${drafts.length} · à relire avant envoi</span></h3>
        <ul class="task-list draft-list">${drafts.map(draftRow).join("")}</ul></section>` : ""}
      <div class="suivi-actions">
        <span class="muted">Demander à l'agent :</span>
        <button class="${tasks.length ? "" : "primary"}" data-ask="checklist">Checklist et échéancier</button>
        ${docChoices.length ? `<select id="doc-choice" aria-label="Document à rédiger">${docChoices.map((k) =>
          `<option value="${k}">${esc(state.meta.document_types[k])}</option>`).join("")}</select>
          <input id="doc-subject" maxlength="300" placeholder="Objet du courrier : de quoi s'agit-il ?" hidden>
          <button data-ask="document">Rédiger</button>` : ""}
        ${role === "soumissionnaire" ? `<button data-ask="go_no_go">Aide au go / no-go</button>` : ""}
      </div>
      <form class="add-task" id="add-task">
        <select name="kind">${Object.entries(KIND_SHORT).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
        <input name="label" placeholder="Ajouter à la main : pièce, échéance ou tâche…" maxlength="300" required>
        <input name="due_at" type="datetime-local" aria-label="Date (facultative, obligatoire pour une échéance)">
        <button type="submit">Ajouter</button>
      </form>
    </div></div>`;
  $("#doc-choice")?.addEventListener("change", (e) => {  // « Autre courrier » : demander l'objet
    $("#doc-subject").hidden = e.target.value !== "courrier";
    if (!$("#doc-subject").hidden) $("#doc-subject").focus();
  });
  $("#add-task").addEventListener("submit", async (e) => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    try {
      await api(`/api/projects/${projectId}/tasks`, {method: "POST", json: {
        kind: data.kind, label: data.label.trim(), due_at: data.due_at ? new Date(data.due_at).toISOString() : null}});
    } catch (error) { return showError(error.message); }
    await refreshProjectCounts(); renderSuivi();
  });
  $("#tab").onchange = async (e) => {
    const id = e.target.dataset?.done;
    if (!id) return;
    try { await api(`/api/tasks/${id}`, {method: "PATCH", json: {done: e.target.checked}}); }
    catch (error) { showError(error.message); }
    await refreshProjectCounts(); renderSuivi();
  };
  $("#tab").onclick = async (e) => {
    const t = e.target.closest?.("button") || e.target, data = t.dataset || {};
    if (data.ask === "document" && $("#doc-choice").value === "courrier") {  // l'agent doit savoir de quoi parler
      const subject = $("#doc-subject").value.trim();
      if (!subject) { $("#doc-subject").focus(); return showError("Indiquez l'objet du courrier à rédiger."); }
      return askAgent(AGENT_REQUESTS.courrier + subject);
    }
    if (data.ask) return askAgent(AGENT_REQUESTS[data.ask === "document" ? $("#doc-choice").value : data.ask]);
    if (data.remove) {
      if (!confirm("Supprimer cet élément du suivi ?")) return;
      try { await api(`/api/tasks/${data.remove}`, {method: "DELETE"}); } catch (error) { showError(error.message); }
      await refreshProjectCounts(); return renderSuivi();
    }
    if (data.deleteDraft) {
      if (!confirm("Supprimer ce document ?")) return;
      try { await api(`/api/drafts/${data.deleteDraft}`, {method: "DELETE"}); } catch (error) { showError(error.message); }
      return renderSuivi();
    }
    if (data.editDraft) {  // éditeur sous la ligne du document
      const draft = drafts.find((d) => d.id === Number(data.editDraft)), li = t.closest("li");
      if (li.nextElementSibling?.classList.contains("draft-editor")) return li.nextElementSibling.remove();
      li.insertAdjacentHTML("afterend", `<li class="draft-editor">
        <input class="doc-title" value="${esc(draft.title)}" maxlength="200" aria-label="Titre">
        <textarea class="doc-content" rows="16" aria-label="Texte">${esc(draft.content)}</textarea>
        <div><button class="primary" data-save-draft="${draft.id}">Enregistrer</button>
          <span class="muted">Les citations [n] sont retirées à l'export Word.</span></div></li>`);
      return;
    }
    if (data.saveDraft) {
      const editor = t.closest(".draft-editor");
      try {
        await api(`/api/drafts/${data.saveDraft}`, {method: "PATCH", json: {
          title: editor.querySelector(".doc-title").value, content: editor.querySelector(".doc-content").value}});
        showNotice("Document enregistré.");
      } catch (error) { return showError(error.message); }
      renderSuivi();
    }
  };
}

async function send(text) {
  const query = (text ?? $("#question").value).trim();
  if (!query) return $("#question").focus();
  const projectId = state.project.id, mode = state.mode;
  const button = $("#go");
  button.disabled = true;
  $("#question").value = "";
  autoGrow($("#question"));
  if (!state.messages.length) $("#thread").innerHTML = "";
  $("#thread").querySelectorAll("details[open]").forEach((d) => d.removeAttribute("open"));
  const turn = document.createElement("section");
  turn.className = "turn";
  turn.innerHTML = `<div class="bubble">${esc(query)}</div><div class="panel pending"><span class="spinner"></span>`
    + (mode === "search" ? "Recherche…" : mode === "agent" ? "L'agent analyse le dossier…"
      : state.conversationId ? "Lecture du fil, recherche et rédaction…" : "Recherche des passages et rédaction…")
    + ` <span class="elapsed muted"></span>`
    + (mode === "agent" ? `<ol class="agent-steps live"></ol>` : "") + `</div>`;
  // Étapes en direct : chaque outil apparaît quand il démarre, coché quand il a fini.
  const live = [], positions = {};  // positions : numéro d'étape -> place dans la liste affichée
  const onEvent = (event) => {
    if (event.type === "step" && event.index in positions) live[positions[event.index]] = event;
    else if (event.type === "step") positions[event.index] = live.push(event) - 1;
    else if (event.type === "note" && event.text) live.push(event);
    else return;
    const list = turn.querySelector(".agent-steps.live");
    if (list) list.innerHTML = live.map(stepItem).join("");
  };
  $("#thread").append(turn);
  turn.scrollIntoView({behavior: "smooth", block: "start"});
  const started = Date.now();
  const timer = setInterval(() => {
    const el = turn.querySelector(".elapsed");
    if (el) el.textContent = `${Math.round((Date.now() - started) / 1000)} s`;
  }, 1000);
  try {
    const body = {query, k: Number($("#k").value), document_id: state.docFilter, conversation_id: state.conversationId};
    const r = mode === "agent"
      ? await streamApi(`/api/projects/${projectId}/agent`, body, onEvent)
      : await api(`/api/projects/${projectId}/${mode}`, {method: "POST", json: body});
    if (state.project?.id !== projectId) return;
    state.conversationId = r.conversation_id;
    state.messages.push({role: "user", content: query}, {role: "assistant", content: r.answer || "", payload: r});
    turn.innerHTML = `<div class="bubble">${esc(query)}</div>` + replyHtml(query, r, true);
    try { state.conversations = await api(`/api/projects/${projectId}/conversations`); } catch {}
    if ($("#conv-select")) renderConversationBar();
    if (r.proposals?.length) refreshProjectCounts();  // badge « à valider » de l'onglet Suivi
  } catch (error) {
    turn.querySelector(".pending").outerHTML = `<div class="error-box">${esc(error.message)}<br>`
      + `<span class="muted">Cette question n'a pas été enregistrée : vous pouvez la renvoyer.</span></div>`;
    if ($("#question") && !$("#question").value) { $("#question").value = query; autoGrow($("#question")); }
  } finally {
    clearInterval(timer);
    button.disabled = false;
    $("#question")?.focus();
  }
}

function sourceCard(s, number, cited) {
  const link = s.document_id
    ? `<a href="/api/documents/${s.document_id}/file#page=${s.page}" target="_blank">Ouvrir à la page ${s.page} ↗</a>` : "";
  return `<article class="source" data-card="${number}">
    <div class="head">
      <span class="num">[${number}]</span>
      <span class="where">${esc(s.filename)}${s.page ? `, page ${s.page}` : ""}</span>
      ${s.section ? `<span class="section">${esc(s.section)}</span>` : ""}
      <span class="score">${cited ? "citée" : ""}${s.score != null ? `${cited ? " · " : ""}score ${s.score.toFixed(4)}` : ""}</span>
    </div>
    <p>${esc(s.content)}</p>
    ${link}
  </article>`;
}

function renderCitations(text, sourceCount) {
  // Transforme [1] ou [1, 3] en pastilles cliquables ; le reste est échappé.
  return esc(text.replace(/\*\*/g, "")).replace(/\[(\d+(?:\s*[,;]\s*\d+)*)\]/g, (match, group) =>
    group.split(/[,;]/).map((n) => {
      n = Number(n);
      return n >= 1 && n <= sourceCount
        ? `<button class="cite" data-src="${n}" title="Voir la source">${n}</button>` : `[${n}]`;
    }).join(""));
}

const FACT_LABELS = {
  ok: (c) => `Vérifié : présent dans la source [${c.found_in.filter((n) => c.cited.includes(n)).join("][")}]`,
  other: (c) => `Attention : absent de la source citée [${c.cited.join("][")}], `
    + `mais présent dans [${c.found_in.join("][")}]. La citation est peut-être fausse.`,
  uncited: (c) => `Phrase sans citation. Valeur présente dans [${c.found_in.join("][")}].`,
  missing: () => "Introuvable dans les passages envoyés au modèle : vérifiez dans le PDF.",
};

function renderAnswer(text, sourceCount, checks) {
  // Découpe la réponse autour des chiffres/dates vérifiés, puis rend chaque morceau.
  let html = "", position = 0;
  for (const c of checks) {
    html += renderCitations(text.slice(position, c.start), sourceCount);
    const target = c.found_in.find((n) => c.cited.includes(n)) ?? c.found_in[0];
    html += `<span class="fact ${c.status}" title="${esc(FACT_LABELS[c.status](c))}"`
      + (target ? ` data-src="${target}"` : "") + `>${esc(c.text)}</span>`;
    position = c.end;
  }
  return html + renderCitations(text.slice(position), sourceCount);
}

function checkSummary(checks) {
  // Affiché seulement s'il y a quelque chose à vérifier ; sinon, un simple ✓ en pied de réponse.
  const bad = checks.filter((c) => c.status !== "ok");
  if (!bad.length) return "";
  const items = bad.map((c) => `<li><b>${esc(c.text)}</b> : ${esc(FACT_LABELS[c.status](c))}</li>`).join("");
  return `<div class="check-summary warn">⚠ ${bad.length} valeur(s) sur ${checks.length} à vérifier :
    <ul>${items}</ul></div>`;
}

// Sources repliées : la réponse d'abord ; un clic sur [n] ou sur « Sources » les déplie.
function renderAsk(r) {
  const cited = new Set(r.cited);
  const others = r.sources.map((s, i) => [s, i + 1]).filter(([, n]) => !cited.has(n));
  const checks = r.checks || [];
  const allGood = checks.length && checks.every((c) => c.status === "ok");
  const label = [r.cited.length && `${r.cited.length} citée${r.cited.length > 1 ? "s" : ""}`,
                 others.length && `${others.length} autre${others.length > 1 ? "s" : ""} passage${others.length > 1 ? "s" : ""}`]
    .filter(Boolean).join(" · ");
  return `<div class="panel">${checkSummary(checks)}
      <div class="answer">${renderAnswer(r.answer, r.sources.length, checks)}</div>
      ${r.sources.length ? `<details class="sources">
        <summary><span class="label">Sources : ${label}</span>
          ${allGood ? `<span class="verified" title="Chaque chiffre et date de la réponse a été retrouvé mot pour mot dans la source citée">`
            + `✓ ${checks.length} chiffre${checks.length > 1 ? "s" : ""} et date${checks.length > 1 ? "s" : ""} vérifié${checks.length > 1 ? "s" : ""}</span>` : ""}
        </summary>
        ${r.cited.map((n) => sourceCard(r.sources[n - 1], n, true)).join("")}
        ${others.length ? `<p class="others-title">Autres passages envoyés au modèle</p>
          ${others.map(([s, n]) => sourceCard(s, n, false)).join("")}` : ""}
      </details>` : ""}
    </div>`;
}

function renderSearch(r, open = true) {
  if (!r.sources.length) return `<div class="panel muted">Aucun passage trouvé.</div>`;
  return `<details ${open ? "open" : ""}><summary>${r.sources.length} passage(s) trouvé(s), sans IA</summary>
    ${r.sources.map((s, i) => sourceCard(s, i + 1, false)).join("")}</details>`;
}

// --- « Mes pièces » : documents permanents de l'entreprise -------------------------------
function validityBadge(doc) {
  if (!doc.expires_on) return "";
  const days = Math.ceil((new Date(doc.expires_on) - new Date()) / 86400000);
  return days < 0 ? `<span class="badge late">expirée</span>`
    : days <= 30 ? `<span class="badge due-near">expire dans ${days} j</span>` : "";
}
const shortDate = (iso) => iso ? new Date(iso).toLocaleDateString("fr-FR") : "";

async function renderPieces() {
  state.project = null;
  showPageLoading();
  let data;
  try { data = await api("/api/company-documents"); } catch (error) { return showPageError(error.message); }
  if (location.hash !== "#/pieces") return;
  const byKind = {};
  data.documents.forEach((d) => { (byKind[d.kind] ||= []).push(d); });
  const row = (d) => `<li>
      <span class="item-label"><b>${esc(d.label)}</b> <span class="muted">· ${esc(d.filename)}</span></span>
      <span class="item-due">${d.issued_on ? `délivrée le ${shortDate(d.issued_on)}` : `<span class="warn">date de délivrance ?</span>`}
        ${d.expires_on ? ` · expire le ${shortDate(d.expires_on)}` : ""}</span> ${validityBadge(d)}
      <a class="item-src" href="/api/company-documents/${d.id}/file">Ouvrir ↓</a>
      <button class="remove" data-delete-piece="${d.id}" title="Supprimer" aria-label="Supprimer">✕</button></li>`;
  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col">
    ${pageHead("Mes pièces", `Les documents permanents de votre entreprise, déposés une fois et réutilisés
      dans le dossier de chaque appel d'offres. Indiquez leur date de délivrance : Plico vérifie qu'ils seront encore
      valables à la date limite de dépôt (« datant de moins de 3 mois »…).`)}
    <form class="panel" id="piece-form">
      <h2>Ajouter une pièce</h2>
      <div class="field-row">
        <select name="kind" required>${Object.entries(data.kinds).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("")}</select>
        <input name="label" maxlength="300" placeholder="Intitulé (ex. : Attestation fiscale 2026)">
      </div>
      <div class="field-row">
        <label class="field"><span>Délivrée le</span><input name="issued_on" type="date"></label>
        <label class="field"><span>Expire le <span class="muted">(si indiqué)</span></span><input name="expires_on" type="date"></label>
        <label class="field"><span>Fichier (PDF, image, Word, 20 Mo au plus)</span>
          <input name="file" type="file" required accept=".pdf,.jpg,.jpeg,.png,.doc,.docx,.xlsx"></label>
      </div>
      <button class="primary" type="submit">Ajouter</button>
    </form>
    ${data.documents.length ? Object.entries(byKind).map(([kind, docs]) => `<section class="suivi-section">
        <h3>${esc(data.kinds[kind])} <span class="muted">${docs.length}</span></h3>
        <ul class="task-list">${docs.map(row).join("")}</ul></section>`).join("")
      : `<p class="muted" style="margin-top:16px">Aucune pièce pour l'instant.</p>`}
  </div></div>`;
  $("#piece-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = e.target.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await api("/api/company-documents", {method: "POST", body: new FormData(e.target)});
      showNotice("Pièce ajoutée.");
      renderPieces();
    } catch (error) { showError(error.message); button.disabled = false; }
  });
  $("#main").onclick = async (e) => {
    const id = e.target.dataset?.deletePiece;
    if (!id || !confirm("Supprimer cette pièce ? Elle sera retirée des dossiers où elle était utilisée.")) return;
    try { await api(`/api/company-documents/${id}`, {method: "DELETE"}); } catch (error) { return showError(error.message); }
    renderPieces();
  };
}

// --- Onglet Dossier : chaque pièce exigée, ses documents, et « prêt à déposer » ---------------
// Une pièce peut demander plusieurs documents (« trois attestations ») : chacun est vérifié.
const PIECE_STATUS_CLASS = {fourni: "eval-favorable", a_confirmer: "kind-piece", expire: "late",
                            a_verifier: "due-near", incomplet: "due-near", manquant: "late"};

async function renderDossier() {
  const project = state.project, projectId = project.id;
  if (!$("#tab .dossier")) $("#tab").innerHTML = `<div class="col"><p class="muted"><span class="spinner"></span>Chargement…</p></div>`;
  let data, pieces, drafts;
  try {
    [data, pieces, drafts] = await Promise.all([api(`/api/projects/${projectId}/dossier`),
      api("/api/company-documents"), api(`/api/projects/${projectId}/drafts`)]);
  } catch (error) {
    $("#tab").innerHTML = `<div class="col"><div class="error-box">${esc(error.message)}</div></div>`;
    return;
  }
  if (state.project?.id !== projectId || state.tab !== "dossier") return;
  const L = data.status_labels;
  const chip = (item) => `<div class="provider-chip ${item.status}">
      <span>${{piece: "📄", document: "✍", fichier: "📎"}[item.type] || ""} ${esc(item.label)}</span>
      ${item.status !== "fourni" ? `<span class="badge ${PIECE_STATUS_CLASS[item.status]}" title="${esc(item.why)}">${esc(L[item.status])}</span>` : ""}
      ${item.matched_by === "ia" ? `<button class="compact" data-confirm="${item.id}">Confirmer</button>` : ""}
      <button class="remove" data-remove-provider="${item.id}" title="Retirer" aria-label="Retirer">✕</button></div>`;
  const adder = (piece) => {
    const used = new Set(piece.providers.map((p) => `${p.type}:${p.ref}`));
    const option = (value, label) => used.has(value) ? "" : `<option value="${value}">${esc(label)}</option>`;
    return `<select data-add="${piece.task_id}" aria-label="Ajouter un document">
      <option value="">+ Ajouter…</option>
      ${pieces.documents.length ? `<optgroup label="Mes pièces">${pieces.documents.map((d) =>
        option(`piece:${d.id}`, `${d.label}${d.issued_on ? ` (${shortDate(d.issued_on)})` : ""}`)).join("")}</optgroup>` : ""}
      ${drafts.length ? `<optgroup label="Documents rédigés">${drafts.map((d) => option(`document:${d.id}`, d.title)).join("")}</optgroup>` : ""}
      <option value="upload">Fichier propre à ce marché…</option></select>
      <input type="file" hidden data-upload="${piece.task_id}" accept=".pdf,.jpg,.jpeg,.png,.doc,.docx,.xlsx">`;
  };
  const rows = data.pieces.map((p, i) => `<tr>
      <td>${i + 1}</td>
      <td><b>${esc(p.label)}</b> ${sourceLinks(p.sources)}
        ${p.validity_months ? `<div class="muted" style="font-size:12px">Doit dater de moins de ${p.validity_months} mois au dépôt</div>` : ""}
        ${p.note && !p.providers.length ? `<div class="muted" style="font-size:12px">${esc(p.note)}</div>` : ""}</td>
      <td class="providers">${p.providers.map(chip).join("")}${adder(p)}</td>
      <td style="white-space:nowrap"><input type="number" min="1" max="20" value="${p.required}" data-required="${p.task_id}"
          aria-label="Nombre de documents exigés" title="Nombre de documents exigés (corrigeable)" class="count-input">
        <span class="muted">exigé(s) · ${p.provided} ok</span></td>
      <td><span class="badge ${PIECE_STATUS_CLASS[p.status]}">${esc(L[p.status])}</span>
        ${p.why ? `<div class="muted" style="font-size:12px">${esc(p.why)}</div>` : ""}</td>
    </tr>`).join("");
  const submitted = data.submitted_at ? `<p class="ok" style="margin:0"><b>✓ Déposé le ${esc(formatDate(data.submitted_at))}</b></p>` : "";
  $("#tab").innerHTML = `<div class="col wide dossier">
    <div class="panel ${data.ready ? "proposal validee" : ""}">
      ${submitted || (data.ready ? `<p class="ok" style="margin:0"><b>✓ Prêt à déposer</b> : toutes les pièces sont fournies, valables à la date limite et confirmées.</p>`
        : `<p style="margin:0"><b>Pas encore prêt</b> <span class="muted">· ${data.blockers.length} point(s)</span></p>
           <ul style="margin:6px 0 0;font-size:13.5px">${data.blockers.slice(0, 12).map((b) => `<li>${esc(b)}</li>`).join("")}</ul>`)}
      <div class="suivi-actions">
        <button id="dossier-suggest">Préparer avec l'IA</button>
        <a href="/api/projects/${projectId}/dossier.zip"><button type="button">Télécharger le dossier (ZIP)</button></a>
        ${project.role === "soumissionnaire" && !data.submitted_at ? `<button class="primary" id="dossier-deposit">Marquer comme déposé</button>` : ""}
        <span class="muted" id="dossier-status"></span>
      </div>
      <p class="muted" style="font-size:12.5px;margin:8px 0 0">Plico prépare ; vous signez, cachetez et déposez. Pensez aux originaux
        ou copies certifiées, au nombre d'exemplaires et au mode de dépôt exigés. Vos pièces permanentes se gèrent dans
        <a href="#/pieces">Mes pièces</a>.</p>
    </div>
    ${data.pieces.length ? `<div class="table-scroll"><table class="gonogo"><thead><tr><th>N°</th><th>Pièce exigée</th>
      <th>Documents fournis</th><th>Nombre</th><th>État</th></tr></thead><tbody>${rows}</tbody></table></div>`
      : `<p class="muted">Aucune pièce dans la checklist : faites-la préparer dans l'onglet <a href="#/p/${projectId}/suivi">Suivi</a>.</p>`}
  </div>`;
  const call = async (path, options) => {
    try { await api(path, options); } catch (error) { showError(error.message); }
    renderDossier();
  };
  $("#tab").onchange = async (e) => {
    const target = e.target, data = target.dataset;
    if (data.add) {
      if (target.value === "upload") return $(`input[data-upload="${data.add}"]`).click();
      const [type, id] = target.value.split(":");
      if (!id) return;
      return call(`/api/tasks/${data.add}/providers`, {method: "POST", json: type === "piece"
        ? {company_document_id: Number(id)} : {draft_id: Number(id)}});
    }
    if (data.upload && target.files[0]) {
      const form = new FormData();
      form.append("file", target.files[0]);
      return call(`/api/tasks/${data.upload}/attachment`, {method: "POST", body: form});
    }
    if (data.required) {
      return call(`/api/tasks/${data.required}/requirement`, {method: "PUT", json: {required_count: Number(target.value) || null}});
    }
  };
  $("#tab").onclick = async (e) => {
    const data = e.target.dataset || {};
    if (data.confirm) return call(`/api/providers/${data.confirm}/confirm`, {method: "POST"});
    if (data.removeProvider) return call(`/api/providers/${data.removeProvider}`, {method: "DELETE"});
    if (e.target.id === "dossier-suggest") {
      e.target.disabled = true;
      $("#dossier-status").innerHTML = `<span class="spinner"></span>Rapprochement des pièces…`;
      try {
        const result = await runJob(`/api/projects/${projectId}/dossier/suggest`, {method: "POST"});
        showNotice(`${result.suggested} pièce(s) examinée(s) : confirme les suggestions.`);
      } catch (error) { showError(error.message); }
      return renderDossier();
    }
    if (e.target.id === "dossier-deposit") {
      const warning = (await api(`/api/projects/${projectId}/dossier`)).ready ? ""
        : "\n\nAttention : le dossier n'est pas prêt.";
      if (!confirm(`Confirmez-vous avoir déposé votre offre ? Le projet passera au statut « Soumis ».${warning}`)) return;
      try { state.project = await api(`/api/projects/${projectId}/deposit`, {method: "POST"}); }
      catch (error) { return showError(error.message); }
      await loadProjects();
      showNotice("Dépôt enregistré : bonne chance !");
      renderProject();
    }
  };
}

// --- Veille des appels d'offres ----------------------------------------------------
// Chaque matin, le worker collecte les avis en ligne et les note selon « Mon entreprise ».
// Le modèle conseille (note, raisons, points bloquants) ; l'utilisateur décide d'y aller.
const scoreClass = (score) => score == null ? "" : score >= 70 ? "high" : score >= 40 ? "mid" : "";

function noticeCard(m) {
  const sourceLabel = m.source === "alerte_email" ? `Alerte e-mail${m.sender ? ` de ${m.sender}` : ""}`
    : {banque_mondiale: "Banque mondiale", dgcmef_bf: "Quotidien des marchés publics (Burkina)"}[m.source] || m.source;
  const reasons = (m.reasons || []).map((r) => `<li>${esc(r)}</li>`).join("");
  const blockers = (m.blockers || []).map((b) => `<li class="blocker">⚠ ${esc(b)}</li>`).join("");
  return `<article class="notice-card" data-notice="${m.id}">
    <div class="notice-score ${scoreClass(m.score)}" title="Note du modèle sur 100">${m.score ?? "?"}</div>
    <div class="notice-body">
      <h3>${esc(m.title)}</h3>
      <div class="notice-meta"><span>${esc(m.country || "")}</span><span>${esc(m.buyer || "")}</span>
        <span>${esc(m.notice_type || "")}</span><span>${esc(sourceLabel)}</span>
        ${m.deadline ? `<span>Limite : ${esc(formatDue(m.deadline))} ${dueBadge(m.deadline, false)}</span>` : ""}
        ${m.verified ? "" : `<span class="warn" title="Référence ou date non retrouvée telle quelle dans la source">⚠ à vérifier</span>`}</div>
      ${reasons || blockers ? `<ul>${reasons}${blockers}</ul>` : ""}
      <div class="notice-actions">
        ${m.project_id ? `<a href="#/p/${m.project_id}">Ouvrir le projet →</a>`
          : `<button type="button" class="primary compact" data-create="${m.id}">Créer le projet</button>`}
        ${/^https?:\/\//i.test(m.url || "") ? `<a href="${esc(m.url)}" target="_blank" rel="noopener">Voir l'avis ↗</a>` : ""}
        <button type="button" class="link" data-dismiss="${m.id}">Masquer</button></div>
    </div></article>`;
}

// « Créer le projet » : le projet est créé, l'avis importé en arrière-plan, puis la fiche lancée.
async function createFromNotice(button) {
  button.disabled = true;
  button.textContent = "Création…";
  let result;
  try { result = await api(`/api/veille/${button.dataset.create}/project`, {method: "POST"}); }
  catch (error) { showError(error.message); button.disabled = false; button.textContent = "Créer le projet"; return; }
  const projectId = result.project.id;
  await loadProjects();
  location.hash = `#/p/${projectId}/documents`;
  if (!result.job) return;
  showNotice("Projet créé : l'avis est en cours d'import, la fiche suivra.");
  try {
    await waitJob(result.job);
    if (state.project?.id === projectId) {
      state.documents = await api(`/api/projects/${projectId}/documents`);
      rerenderProject();
    }
    await runFiche(projectId);
    showNotice("Avis importé et fiche de synthèse prête : vérifiez-la, puis obtenez le dossier complet (DAO).");
  } catch (error) { showError(`Import de l'avis : ${error.message}`); }
}

async function renderVeille() {
  state.project = null;
  document.querySelectorAll(".project-item.active").forEach((el) => el.classList.remove("active"));
  $("#nav-veille").classList.add("on");
  showPageLoading();
  let data;
  try { data = await api("/api/veille"); } catch (error) { return showPageError(error.message); }
  if (location.hash !== "#/veille") return;
  const s = data.settings, chosen = new Set(s.countries);
  const good = data.matches.filter((m) => (m.score ?? 0) >= 40), weak = data.matches.filter((m) => (m.score ?? 0) < 40);
  const sources = data.sources.map((src) => `<li>${esc(src.label)} : `
    + (src.last_run_at ? `dernier passage le ${esc(formatDate(src.last_run_at))}, ${src.last_items} nouveau(x) avis` : "jamais lu")
    + (src.source === "dgcmef_bf" && src.cursor ? ` · dernier Quotidien lu : n°${esc(src.cursor)}` : "")
    + (src.last_error ? ` · <span class="err">erreur : ${esc(src.last_error)}</span>` : "") + `</li>`).join("");
  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col">
    ${pageHead("Veille des appels d'offres", `Chaque matin, Plico lit les avis publiés (Banque mondiale ; Quotidien des
      marchés publics du Burkina ; vos alertes e-mail) et note ceux de vos pays selon « Mon entreprise ». La note est un
      avis : c'est vous qui décidez.`)}
    <details class="panel veille-settings" ${s.enabled ? "" : "open"}>
      <summary style="margin:0"><b>Réglages</b> <span class="muted">· ${s.enabled ? `active, ${s.countries.length || "tous les"} pays` : "désactivée"}</span></summary>
      ${data.has_profile ? "" : `<p class="warn" style="font-size:13.5px">Présentez d'abord votre entreprise dans « Mon entreprise » :
        c'est sur ce texte (activités, références) que se fait le tri.</p>`}
      <label class="check-row" style="margin-top:10px"><input type="checkbox" id="watch-enabled" ${s.enabled ? "checked" : ""}>
        Activer la veille du matin</label>
      <label class="check-row"><input type="checkbox" id="watch-email" ${s.email ? "checked" : ""}>
        Recevoir chaque matin par e-mail les meilleurs nouveaux avis (note de 50 ou plus)
        ${data.email_enabled ? "" : `<span class="muted">(envoi d'e-mails pas encore configuré sur ce serveur)</span>`}</label>
      <p class="muted" style="font-size:13px;margin:10px 0 0">Pays visés (aucun coché : tous) :</p>
      <div class="country-grid">${data.countries.map((c) => `<label><input type="checkbox" value="${esc(c)}" ${chosen.has(c) ? "checked" : ""}>${esc(c)}</label>`).join("")}</div>
      <label class="field"><span>Mots-clés <span class="muted">(facultatif, en plus de votre présentation)</span></span>
        <input id="watch-keywords" maxlength="1000" value="${esc(s.keywords || "")}" placeholder="maintenance informatique, réseaux, fourniture de matériel…"></label>
      <div class="dialog-actions" style="justify-content:flex-start"><button class="primary" id="watch-save">Enregistrer</button></div>
    </details>
    <details class="panel" style="margin-top:12px" id="alerts-box">
      <summary style="margin:0"><b>Alertes e-mail des portails</b> <span class="muted">· pour les portails qui n'ouvrent pas
        leurs données (Maroc, Sénégal, Côte d'Ivoire…) : ils envoient des alertes à leurs abonnés</span></summary>
      ${data.alerts.address ? `<p style="font-size:13.5px">Votre adresse d'alertes : <code id="alert-address">${esc(data.alerts.address)}</code>
          <button type="button" class="compact" id="alert-copy">Copier</button>
          <button type="button" class="link" id="alert-renew">Nouvelle adresse</button><br>
          <span class="muted">Abonnez-la aux alertes des portails, ou faites suivre automatiquement vos alertes vers elle.
          Les avis reçus ne sont visibles que par vous.</span></p>`
        : `<p class="muted" style="font-size:13px">La relève automatique d'une boîte d'alertes n'est pas encore configurée sur
          ce serveur. En attendant, collez ici une alerte reçue dans votre messagerie.</p>`}
      <textarea id="alert-text" rows="5" placeholder="Collez ici le texte d'une alerte (ou le message complet, avec ses en-têtes)"></textarea>
      <div class="suivi-actions"><button id="alert-paste">Analyser l'alerte</button>
        <label class="muted" style="font-size:13px">ou un fichier .eml : <input type="file" id="alert-file" accept=".eml,message/rfc822"></label>
        <span class="muted" id="alert-status"></span></div>
      ${data.alerts.recent.length ? `<h2 style="margin-top:14px">Dernières alertes lues</h2><ul class="source-list">
        ${data.alerts.recent.map((a) => `<li>${esc(formatDate(a.received_at))} · ${esc(a.sender || "alerte collée")} · ${esc(a.subject || "")}
          · ${a.error ? `<span class="err">${esc(a.error)}</span>` : `${a.notices} avis`}</li>`).join("")}</ul>` : ""}
    </details>
    <div class="suivi-actions"><button id="watch-run" ${s.enabled && data.has_profile ? "" : "disabled"}>Lancer la veille maintenant</button>
      <span class="muted" id="watch-status"></span></div>
    ${good.length ? good.map(noticeCard).join("")
      : `<div class="panel" style="margin-top:12px"><p class="muted" style="margin:0">${s.enabled
          ? "Aucun avis ouvert ne correspond pour l'instant. La veille repasse chaque matin."
          : "Activez la veille pour recevoir chaque matin les avis qui correspondent à votre entreprise."}</p></div>`}
    ${weak.length ? `<details style="margin-top:12px"><summary>${weak.length} avis peu pertinents (note < 40)</summary>
      ${weak.map(noticeCard).join("")}</details>` : ""}
    ${sources ? `<h2 style="margin-top:22px">Sources</h2><ul class="source-list">${sources}</ul>` : ""}
  </div></div>`;
  $("#watch-save").addEventListener("click", async () => {
    const countries = [...$("#main").querySelectorAll(".country-grid input:checked")].map((i) => i.value);
    try {
      await api("/api/veille/settings", {method: "PUT", json: {enabled: $("#watch-enabled").checked, countries,
        keywords: $("#watch-keywords").value, email: $("#watch-email").checked}});
      showNotice("Réglages de veille enregistrés.");
      renderVeille();
    } catch (error) { showError(error.message); }
  });
  $("#watch-run").addEventListener("click", async (e) => {
    e.target.disabled = true;
    $("#watch-status").innerHTML = `<span class="spinner"></span>Lecture des sources et tri… (une à deux minutes)`;
    try {
      const result = await runJob("/api/veille/refresh", {method: "POST"});
      showNotice(`Veille terminée : ${result.scored} avis noté(s).`);
      renderVeille();
    } catch (error) { showError(error.message); e.target.disabled = false; $("#watch-status").textContent = ""; }
  });
  const analyse = async (request) => {
    $("#alert-status").innerHTML = `<span class="spinner"></span>Lecture de l'alerte…`;
    try {
      const result = await runJob(...request);
      showNotice(`${result.added} nouvel(s) avis lu(s) dans l'alerte, ${result.scored} noté(s).`);
      renderVeille();
    } catch (error) { showError(error.message); $("#alert-status").textContent = ""; }
  };
  $("#alert-paste").addEventListener("click", () => {
    const text = $("#alert-text").value.trim();
    if (text.length < 20) return showError("Collez d'abord le texte d'une alerte.");
    analyse(["/api/veille/alerts", {method: "POST", json: {text}}]);
  });
  $("#alert-file").addEventListener("change", (e) => {
    if (!e.target.files[0]) return;
    const form = new FormData();
    form.append("file", e.target.files[0]);
    analyse(["/api/veille/alerts/file", {method: "POST", body: form}]);
  });
  $("#alert-copy")?.addEventListener("click", () =>
    navigator.clipboard?.writeText($("#alert-address").textContent).then(() => showNotice("Adresse copiée.")));
  $("#alert-renew")?.addEventListener("click", async () => {
    if (!confirm("Créer une nouvelle adresse ? L'ancienne ne recevra plus rien : pensez à mettre à jour vos abonnements.")) return;
    try { await api("/api/veille/alerts/address", {method: "POST"}); } catch (error) { return showError(error.message); }
    renderVeille();
  });
  $("#main").onclick = async (e) => {  // un seul gestionnaire, même si la page est redessinée
    if (e.target.dataset?.create) return createFromNotice(e.target);
    const id = e.target.dataset?.dismiss;
    if (!id) return;
    try { await api(`/api/veille/${id}/dismiss`, {method: "POST"}); } catch (error) { return showError(error.message); }
    e.target.closest(".notice-card").remove();
  };
}

// --- Comptes : connexion, inscription sur invitation, mon compte, invitations ---------
// Un œil dans chaque champ de mot de passe, pour vérifier sa saisie. Pas dans celui de la clé d'IA.
function addPasswordEyes(root = document) {
  root.querySelectorAll('input[type="password"][autocomplete$="-password"]').forEach((input) => {
    const box = document.createElement("div"), eye = document.createElement("button");
    box.className = "pw";
    eye.type = "button";
    eye.innerHTML = `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/><path class="slash" d="M4 4l16 16"/></svg>`;
    eye.addEventListener("click", () => showPassword(box, input.type === "password"));
    input.replaceWith(box);
    box.append(input, eye);
    showPassword(box, false);
  });
}
function showPassword(box, visible) {
  const eye = $("button", box);
  $("input", box).type = visible ? "text" : "password";
  eye.classList.toggle("on", visible);
  eye.title = visible ? "Masquer le mot de passe" : "Afficher le mot de passe";
  eye.setAttribute("aria-label", eye.title);
}
// Masqués de nouveau à l'envoi, au changement d'écran et à la fermeture de « Mon compte ».
const hidePasswords = () => document.querySelectorAll(".pw").forEach((box) => showPassword(box, false));
addPasswordEyes();

let authMode = "login", resetToken = null;

async function showLogin() {
  state.me = null;
  $("#auth").hidden = false;
  try { $("#auth-first").hidden = (await api("/api/auth/status")).has_users; } catch {}
  (authMode === "reset" ? $("#auth-form").elements.password : $("#auth-form").elements.email).focus();
}

// Quatre écrans dans le même cadre : connexion, inscription, mot de passe oublié, nouveau mot de passe.
const AUTH_MODES = {
  login: {submit: "Se connecter", password: "Mot de passe"},
  signup: {submit: "Créer mon compte", password: "Mot de passe"},
  forgot: {submit: "Recevoir un lien", title: "Mot de passe oublié",
           help: "Indiquez l'adresse de votre compte : vous recevrez un lien pour choisir un nouveau mot de passe."},
  reset: {submit: "Choisir ce mot de passe", password: "Nouveau mot de passe", title: "Nouveau mot de passe",
          help: "Choisissez votre nouveau mot de passe. Vous serez connecté, et vos autres appareils déconnectés."},
};

function setAuthMode(mode) {
  authMode = mode;
  hidePasswords();
  const settings = AUTH_MODES[mode], form = $("#auth-form");
  $("#auth").querySelectorAll("[data-auth]").forEach((b) => b.classList.toggle("on", b.dataset.auth === mode));
  $("#auth-tabs").hidden = !["login", "signup"].includes(mode);
  $("#auth-title").hidden = !settings.title;
  $("#auth-title").textContent = settings.title || "";
  $("#auth-help").hidden = !settings.help;
  $("#auth-help").textContent = settings.help || "";
  $("#auth").querySelectorAll(".signup-only").forEach((el) => { el.hidden = mode !== "signup"; });
  $("#auth").querySelectorAll(".new-password-only").forEach((el) => { el.hidden = !["signup", "reset"].includes(mode); });
  $("#auth-email").hidden = mode === "reset";
  $("#auth-password").hidden = mode === "forgot";
  form.elements.email.required = mode !== "reset";
  form.elements.password.required = mode !== "forgot";
  form.elements.invitation.required = form.elements.accept_terms.required = mode === "signup";
  form.elements.password.autocomplete = ["signup", "reset"].includes(mode) ? "new-password" : "current-password";
  $("#auth-password-label").textContent = settings.password || "Mot de passe";
  $("#auth-submit").textContent = settings.submit;
  $("#auth-submit").hidden = false;
  $("#auth-forgot").hidden = mode !== "login";
  $("#auth-back").hidden = !["forgot", "reset"].includes(mode);
  $("#auth-error").hidden = $("#auth-notice").hidden = true;
  $("#auth-code").hidden = true;  // demandé seulement après un mot de passe juste
  form.elements.code.value = "";
  // Le premier compte a pu être créé entre-temps (create-admin) : on revérifie.
  api("/api/auth/status").then((s) => { $("#auth-first").hidden = s.has_users; }).catch(() => {});
}
$("#auth").querySelectorAll("[data-auth]").forEach((b) => b.addEventListener("click", () => setAuthMode(b.dataset.auth)));
$("#auth-forgot").addEventListener("click", () => { setAuthMode("forgot"); $("#auth-form").elements.email.focus(); });
$("#auth-back").addEventListener("click", () => {
  resetToken = null;
  if (location.hash.startsWith("#/reset/")) history.replaceState(null, "", location.pathname);
  setAuthMode("login");
});

$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  hidePasswords();
  const data = Object.fromEntries(new FormData(e.target));
  const requests = {
    login: ["/api/auth/login", {email: data.email, password: data.password, code: data.code || null}],
    signup: ["/api/auth/signup", {email: data.email, password: data.password, invitation: data.invitation,
                                  accept_terms: Boolean(data.accept_terms)}],
    forgot: ["/api/auth/forgot", {email: data.email}],
    reset: ["/api/auth/reset", {token: resetToken, password: data.password}],
  };
  const [path, body] = requests[authMode];
  $("#auth-submit").disabled = true;
  $("#auth-error").hidden = true;
  try {
    const result = await api(path, {method: "POST", json: body});
    if (authMode === "reset" && result.needs_login) {  // double authentification : se connecter avec le code
      resetToken = null;
      history.replaceState(null, "", location.pathname);
      e.target.reset();
      setAuthMode("login");
      $("#auth-notice").textContent = "Mot de passe changé. Connectez-vous avec le nouveau mot de passe, "
        + "puis le code de votre application d'authentification.";
      $("#auth-notice").hidden = false;
      return;
    }
    if (authMode === "forgot") {  // même réponse que l'adresse ait un compte ou non
      $("#auth-notice").textContent = `Si un compte existe pour ${data.email}, un e-mail avec un lien vient de `
        + "partir. Il est valable 1 heure. Pensez à regarder dans les indésirables.";
      $("#auth-notice").hidden = false;
      $("#auth-submit").hidden = true;
      return;
    }
    e.target.reset();
    if (authMode === "reset") {
      resetToken = null;
      history.replaceState(null, "", location.pathname);  // le lien ne sert qu'une fois : on l'efface
      showNotice("Mot de passe changé : vous êtes connecté.");
      setAuthMode("login");
    }
    $("#auth").hidden = true;
    await startApp();
  } catch (error) {
    if (authMode === "login" && error.body?.needs_code) {  // mot de passe juste, code demandé
      const first = $("#auth-code").hidden;
      $("#auth-code").hidden = false;
      e.target.elements.code.value = "";
      e.target.elements.code.focus();
      if (first) return;  // première demande : pas une erreur, juste l'étape suivante
    }
    $("#auth-error").textContent = error.message;
    $("#auth-error").hidden = false;
  } finally { $("#auth-submit").disabled = false; }
});

function renderAccountBox() {
  const me = state.me;
  const initials = me ? me.email.split("@")[0].split(/[._-]+/).filter(Boolean).slice(0, 2)
    .map((part) => part[0].toUpperCase()).join("") || "?" : "";
  $("#account-box").innerHTML = me ? `<div class="account-row">
      <button type="button" class="user-chip" id="open-account" title="Mon compte : utilisation, mot de passe, appareils, données">
        <span class="avatar" aria-hidden="true">${esc(initials)}</span>
        <span class="who"><b>${esc(me.email)}</b><small>${me.is_admin ? "Administrateur · " : ""}Mon compte</small></span></button>
      <button type="button" class="icon-btn" id="logout" title="Se déconnecter" aria-label="Se déconnecter">
        <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3M10 17l-5-5 5-5M5 12h11"/></svg></button></div>` : "";
  $("#nav-admin").hidden = !me?.is_admin;
  $("#open-account")?.addEventListener("click", openAccount);
  $("#logout")?.addEventListener("click", async () => {
    try { await api("/api/auth/logout", {method: "POST"}); } catch {}
    location.href = "/";  // la page d'accueil
  });
}

async function openAccount() {
  try { state.me = await api("/api/me"); } catch (error) { return showError(error.message); }
  const me = state.me, L = me.limits;
  const bar = (label, used, limit) => {
    const share = Math.min(100, Math.round(100 * used / limit));
    return `<div class="usage-row">${label} : <b>${used}</b> / ${limit}
      <div class="progress ${used >= limit ? "full" : ""}"><span style="width:${share}%"></span></div></div>`;
  };
  $("#account-email").textContent = `${me.email} · compte créé le ${new Date(me.created_at).toLocaleDateString("fr-FR")}`;
  $("#account-usage").innerHTML = L
    ? `<h2>Utilisation · se renouvelle chaque jour à minuit</h2>
       ${bar("Requêtes à l'IA aujourd'hui (questions, agent, fiches)", me.usage.ia, L.ia)}
       ${bar("Pages importées aujourd'hui", me.usage.pages, L.pages)}
       ${bar("Pages stockées au total", me.pages_total, L.pages_total)}`
    : `<p class="muted" style="margin:0">Administrateur : pas de quota. ${me.pages_total} pages stockées.</p>`;
  renderAiKey(me);
  $("#email-reminders").checked = me.email_reminders;
  $("#email-note").textContent = me.email_enabled ? "" : "(l'envoi d'e-mails n'est pas encore configuré sur ce serveur)";
  renderSessions();
  renderTwoFactor(me);
  if (!$("#account-dialog").open) $("#account-dialog").showModal();
}

// --- Double authentification (Mon compte) ------------------------------------------------
function renderTwoFactor(me, setup = null) {
  const info = me.two_factor || {}, body = $("#twofa-body");
  $("#twofa-state").textContent = me.totp_enabled ? "· active" : info.required ? "· obligatoire, à activer" : "· inactive";
  if (info.required && !me.totp_enabled) $("#twofa-box").open = true;
  if (!info.available) {
    body.innerHTML = `<p style="font-size:13px;margin:8px 0">Indisponible sur ce serveur : la clé de chiffrement
      PLICO_SECRET_KEY n'est pas configurée.</p>`;
    return;
  }
  if (me.totp_enabled) {
    body.innerHTML = `<p style="font-size:13px;margin:8px 0"><span class="ok">✓ Active.</span> À chaque connexion, Plico
      vous demande le code de votre application d'authentification. Codes de secours restants :
      <b>${info.recovery_codes_left}</b>${info.recovery_codes_left < 3 ? " (pensez à en régénérer : retirez puis réactivez)" : ""}.</p>
      ${info.required ? `<p class="muted" style="font-size:12.5px">Obligatoire pour les administrateurs : la retirer
        ferme l'accès à l'administration.</p>` : ""}
      <div class="field-row">
        <input name="twofa_password" type="password" autocomplete="current-password" placeholder="Mot de passe">
        <input name="twofa_code" inputmode="numeric" autocomplete="one-time-code" placeholder="Code actuel">
        <button type="button" class="danger" id="twofa-disable">Retirer</button></div>`;
    addPasswordEyes(body);
    $("#twofa-disable").onclick = async () => {
      const form = $("#account-dialog form");
      try {
        await api("/api/me/2fa/disable", {method: "POST", json: {password: form.elements.twofa_password.value,
                                                                  code: form.elements.twofa_code.value}});
      } catch (error) { return showError(error.message); }
      showNotice("Double authentification retirée.");
      openAccount();
    };
    return;
  }
  if (!setup) {
    body.innerHTML = `<p style="font-size:13px;margin:8px 0">En plus du mot de passe, un code à 6 chiffres affiché par
      une application sur votre téléphone (Google Authenticator, Microsoft Authenticator, Aegis, 1Password…).
      Un mot de passe volé ne suffit plus pour entrer dans votre compte.${info.required
        ? " <b>Obligatoire pour accéder à l'administration.</b>" : ""}</p>
      <button type="button" class="primary compact" id="twofa-start">Activer</button>`;
    $("#twofa-start").onclick = async () => {
      try { renderTwoFactor(me, await api("/api/me/2fa/start", {method: "POST"})); }
      catch (error) { showError(error.message); }
    };
    return;
  }
  body.innerHTML = `<ol style="font-size:13px;padding-left:18px;margin:8px 0">
      <li>Dans votre application d'authentification, ajoutez un compte en scannant ce QR code.</li>
      <li>Saisissez ci-dessous le code à 6 chiffres qu'elle affiche.</li></ol>
    <div class="twofa-qr"><img src="${setup.qr}" alt="QR code à scanner avec l'application d'authentification">
      <div style="font-size:12.5px;max-width:260px"><span class="muted">Pas de lecteur de QR code ? Saisissez cette clé
        dans l'application :</span><div class="twofa-secret">${esc(setup.secret.match(/.{1,4}/g).join(" "))}</div></div></div>
    <div class="field-row"><input name="twofa_confirm" inputmode="numeric" autocomplete="one-time-code" placeholder="123 456" maxlength="7">
      <button type="button" class="primary" id="twofa-confirm">Confirmer</button></div>`;
  $("#account-dialog form").elements.twofa_confirm.focus();
  $("#twofa-confirm").onclick = async () => {
    let result;
    try {
      result = await api("/api/me/2fa/confirm", {method: "POST",
                                                  json: {code: $("#account-dialog form").elements.twofa_confirm.value}});
    } catch (error) { return showError(error.message); }
    const text = ["Plico : codes de secours de la double authentification", me.email, "",
                  "Chaque code ne sert qu'une fois. Gardez-les en lieu sûr, hors de ce téléphone.", "",
                  ...result.recovery_codes].join("\n");
    body.innerHTML = `<p style="font-size:13px;margin:8px 0"><span class="ok">✓ Double authentification active.</span>
      ${result.closed_sessions ? `${result.closed_sessions} autre(s) appareil(s) déconnecté(s). ` : ""}
      Voici vos <b>codes de secours</b>, pour entrer si vous perdez votre téléphone. Ils ne seront <b>plus jamais
      affichés</b> : notez-les ou téléchargez-les, et gardez-les en lieu sûr.</p>
      <ul class="recovery-codes">${result.recovery_codes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>
      <div class="field-row"><button type="button" id="twofa-download">Télécharger (.txt)</button>
        <button type="button" class="primary" id="twofa-done">J'ai mis mes codes de côté</button></div>`;
    $("#twofa-download").onclick = () => {
      const url = URL.createObjectURL(new Blob([text], {type: "text/plain;charset=utf-8"}));
      const link = Object.assign(document.createElement("a"), {href: url, download: "plico-codes-de-secours.txt"});
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    };
    $("#twofa-done").onclick = () => openAccount();
  };
}

// Appareil lisible à partir du User-Agent : « Edge sur Windows », « Safari sur iPhone »…
function deviceName(agent) {
  if (!agent) return "Appareil inconnu";
  const browser = /Edg\//.test(agent) ? "Edge" : /OPR\//.test(agent) ? "Opera" : /Firefox\//.test(agent) ? "Firefox"
    : /Chrome\//.test(agent) ? "Chrome" : /Safari\//.test(agent) ? "Safari" : "Navigateur";
  const system = /iPhone/.test(agent) ? "iPhone" : /iPad/.test(agent) ? "iPad" : /Android/.test(agent) ? "Android"
    : /Windows/.test(agent) ? "Windows" : /Mac OS X/.test(agent) ? "Mac" : /Linux/.test(agent) ? "Linux" : "";
  return system ? `${browser} sur ${system}` : browser;
}

async function renderSessions() {
  let sessions;
  try { sessions = await api("/api/me/sessions"); } catch (error) {
    $("#session-list").innerHTML = `<li class="err">${esc(error.message)}</li>`;
    return;
  }
  $("#sessions-count").textContent = `· ${sessions.length}`;
  $("#sessions-close-others").hidden = sessions.length < 2;
  $("#session-list").innerHTML = sessions.map((s) => `<li>
      <span class="item-label">${esc(deviceName(s.user_agent))}${s.current ? ` <span class="badge admin">cet appareil</span>` : ""}
        <small>${s.ip ? `${esc(s.ip)} · ` : ""}connecté le ${esc(formatDate(s.created_at))} · actif le ${esc(formatDate(s.last_seen_at))}</small></span>
      ${s.current ? "" : `<button type="button" class="compact" data-close-session="${s.id}">Déconnecter</button>`}</li>`).join("");
}
$("#session-list").addEventListener("click", async (e) => {
  const id = e.target.dataset?.closeSession;
  if (!id) return;
  try { await api(`/api/me/sessions/${id}`, {method: "DELETE"}); } catch (error) { return showError(error.message); }
  showNotice("Appareil déconnecté.");
  renderSessions();
});
$("#sessions-close-others").addEventListener("click", async () => {
  if (!confirm("Déconnecter tous vos autres appareils ? Vous restez connecté ici.")) return;
  try {
    const result = await api("/api/me/sessions/close-others", {method: "POST"});
    showNotice(`${result.closed} appareil(s) déconnecté(s).`);
  } catch (error) { return showError(error.message); }
  renderSessions();
});
$("#account-export").addEventListener("click", async (e) => {
  e.preventDefault();
  const link = e.currentTarget;
  link.textContent = "Préparation du fichier…";
  try { await download("/api/me/export", "mes-donnees-plico.zip"); }
  catch (error) { showError(error.message); }
  finally { link.textContent = "Télécharger mes données (.zip)"; }
});

function renderAiKey(me) {
  const form = $("#account-dialog form"), key = me.ai_key;
  form.elements.ai_provider.innerHTML = me.ai_providers.map((p) => `<option value="${p}">${p}</option>`).join("");
  $("#ai-key-current").innerHTML = !me.ai_key_enabled
    ? `<p class="muted" style="font-size:13px">Indisponible sur ce serveur (PLICO_SECRET_KEY n'est pas configurée).</p>`
    : key ? `<p style="font-size:13px" class="ok">✓ Clé ${esc(key.provider)} · ${esc(key.model)} · …${esc(key.last4 || "")}
        <button type="button" class="compact" id="ai-key-delete">Retirer</button></p>` : "";
  $("#ai-key-form").hidden = !me.ai_key_enabled;
  $("#ai-key-delete")?.addEventListener("click", async () => {
    try { await api("/api/me/ai-key", {method: "DELETE"}); } catch (error) { return showError(error.message); }
    showNotice("Clé retirée : vos requêtes repassent par Plico, avec le quota.");
    openAccount();
  });
  if (key) $("#ai-key-box").open = true;
}
$("#ai-key-save").addEventListener("click", async (e) => {
  const form = $("#account-dialog form");
  e.target.disabled = true;
  e.target.textContent = "Vérification…";
  try {
    await api("/api/me/ai-key", {method: "PUT", json: {provider: form.elements.ai_provider.value,
      model: form.elements.ai_model.value, api_key: form.elements.ai_key.value}});
    form.elements.ai_key.value = form.elements.ai_model.value = "";
    showNotice("Clé vérifiée et enregistrée : vos requêtes passent maintenant par elle.");
    openAccount();
  } catch (error) { showError(error.message); }
  finally { e.target.disabled = false; e.target.textContent = "Vérifier et enregistrer"; }
});
$("#email-reminders").addEventListener("change", async (e) => {
  try { await api("/api/me", {method: "PATCH", json: {email_reminders: e.target.checked}}); }
  catch (error) { showError(error.message); e.target.checked = !e.target.checked; }
});
$("#account-close").addEventListener("click", () => $("#account-dialog").close());
// Double authentification activée depuis la page Administration : on y revient avec le nouvel état.
$("#account-dialog").addEventListener("close", () => { hidePasswords(); if (location.hash === "#/admin") render(); });
$("#password-save").addEventListener("click", async () => {
  const form = $("#account-dialog form");
  try {
    await api("/api/me/password", {method: "POST", json: {current: form.elements.current.value, new: form.elements.new.value}});
    form.elements.current.value = form.elements.new.value = "";
    showNotice("Mot de passe changé. Vos autres appareils sont déconnectés.");
  } catch (error) { showError(error.message); }
});
$("#account-delete").addEventListener("click", async () => {
  const form = $("#account-dialog form");
  if (!confirm("Supprimer définitivement votre compte et toutes ses données ? C'est irréversible.")) return;
  try {
    const result = await api("/api/me", {method: "DELETE", json: {password: form.elements.delete_password.value}});
    $("#account-dialog").close();
    location.hash = "";
    showNotice(`Compte supprimé, avec ses ${result.projects} projet(s).`);
    showLogin();
  } catch (error) { showError(error.message); }
});

// --- Administration : comptes, invitations, journal de sécurité (administrateurs seulement) -------
const shortDateTime = (iso) => iso ? new Date(iso).toLocaleString("fr-FR", {dateStyle: "short", timeStyle: "short"}) : "-";

// État du service : file des tâches, worker, base, sources de veille (voir plico/monitoring.py).
function renderServiceStatus(status) {
  if (!status) return `<section class="panel"><h2>État du service</h2>
    <p class="err" style="margin:0">Impossible de lire l'état du service : la base répond-elle ?</p></section>`;
  const tile = (label, value, note, cls = "") => `<div class="kpi ${cls}"><span class="k-label">${label}</span>
      <span class="k-value">${value}</span><span class="k-note">${note}</span></div>`;
  const ago = (minutes) => minutes == null ? "jamais" : minutes < 1 ? "à l'instant" : `il y a ${minutes} min`;
  const {jobs, database, pool} = status;
  const failures = status.recent_failures.map((f) => `<li><span class="item-label">${esc(f.kind)}
      <span class="muted"> · ${esc(shortDateTime(f.finished_at))}</span></span><span class="muted">${esc(f.error || "")}</span></li>`).join("");
  const sources = status.sources.map((s) => `<li><span class="item-label">${esc(s.label)}
      <span class="muted"> · dernier passage ${esc(shortDateTime(s.last_run_at))}</span></span>
      ${s.last_error ? `<span class="err">${esc(s.last_error)}</span>` : `<span class="ok">✓ ${s.last_items ?? 0} nouveau(x)</span>`}</li>`).join("");
  return `<section class="panel">
    <h2>État du service ${status.ok ? `<span class="badge" style="color:var(--ok)">tout va bien</span>`
      : `<span class="badge off">${status.warnings.length} point(s) à surveiller</span>`}</h2>
    ${status.warnings.length ? `<ul class="status-warnings">${status.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}
    <div class="kpis">
      ${tile("Worker", ago(status.worker_silent_minutes), "dernier signe de vie", status.worker_silent_minutes == null || status.worker_silent_minutes >= 5 ? "alert" : "")}
      ${tile("Tâches en attente", jobs.queued, status.oldest_wait_minutes != null ? `la plus ancienne : ${status.oldest_wait_minutes} min`
        : `${jobs.running} en cours`, status.oldest_wait_minutes >= 5 ? "alert" : "")}
      ${tile("Tâches sur 24 h", jobs.done_24h, `${jobs.failed_24h} en échec`, jobs.failed_24h ? "alert" : "")}
      ${tile("Base de données", `${Math.round(database.size / 1048576)} Mo`, `${database.connections} connexions sur ${database.max_connections}`)}
    </div>
    <p class="muted" style="font-size:12.5px;margin:0">Réserve de connexions de ce processus : ${pool.size - pool.available} prêtée(s)
      sur ${pool.size} ouverte(s), ${pool.max} au plus${pool.waiting ? `, <b>${pool.waiting} requête(s) en attente</b>` : ""}.
      Suivi des erreurs : ${status.error_tracking ? "Sentry activé" : "Sentry non configuré (variable SENTRY_DSN)"}.</p>
    ${failures ? `<details style="margin-top:10px"><summary class="muted" style="font-size:13px">Derniers échecs</summary>
      <ul class="task-list">${failures}</ul></details>` : ""}
    ${sources ? `<details style="margin-top:6px"><summary class="muted" style="font-size:13px">Sources de la veille</summary>
      <ul class="task-list">${sources}</ul></details>` : ""}
  </section>`;
}

async function renderAdmin() {
  state.project = null;
  if (!state.me?.is_admin) return showPageError("Cette page est réservée aux administrateurs.");
  if (state.me.two_factor?.required && !state.me.totp_enabled) {
    $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col">${pageHead("Administration")}
      <section class="panel"><h2>Double authentification requise</h2>
        <p style="margin:0 0 12px">L'administration donne accès à tous les comptes et au journal de sécurité : un mot de
          passe seul ne suffit pas. Activez la double authentification (2 minutes, avec une application
          d'authentification sur votre téléphone), puis revenez ici.</p>
        <button type="button" class="primary" id="admin-enable-2fa">Activer la double authentification</button></section>
      </div></div>`;
    $("#admin-enable-2fa").onclick = () => openAccount();
    return;
  }
  showPageLoading();
  let users, invitations, audit, requests, status;
  try {
    [users, invitations, audit, requests, status] = await Promise.all([
      api("/api/admin/users"), api("/api/admin/invitations"), api("/api/admin/audit"),
      api("/api/admin/access-requests"), api("/api/admin/status").catch(() => null)]);
  } catch (error) { return showPageError(error.message); }
  if (location.hash !== "#/admin") return;
  const userRow = (u) => `<tr class="${u.disabled_at ? "disabled" : ""}">
      <td><b>${esc(u.email)}</b> ${u.is_admin ? `<span class="badge admin">admin</span>` : ""}
        ${u.disabled_at ? `<span class="badge off" title="Désactivé le ${esc(shortDateTime(u.disabled_at))}">désactivé</span>` : ""}
        ${u.has_own_key ? `<span class="badge" title="Utilise sa propre clé d'IA">clé perso</span>` : ""}
        ${u.totp_enabled ? `<span class="badge" title="Double authentification active">2FA</span>` : ""}
        <div class="muted" style="font-size:12px">créé le ${esc(shortDate(u.created_at))} · dernière connexion : ${esc(shortDateTime(u.last_login_at))}</div></td>
      <td data-label="Projets">${u.projects}</td><td data-label="Pages">${u.pages}</td><td data-label="IA auj.">${u.ia_today}</td><td data-label="Sessions">${u.sessions}</td>
      <td><div class="actions">${u.id === state.me.id ? `<span class="muted" style="font-size:12px">vous</span>` : `
        <button type="button" class="compact" data-reset-link="${u.id}">Lien de mot de passe</button>
        ${u.disabled_at ? `<button type="button" class="compact" data-enable="${u.id}">Réactiver</button>`
          : `<button type="button" class="compact danger" data-disable="${u.id}" data-email="${esc(u.email)}">Désactiver</button>`}`}
      </div></td></tr>`;
  const invitationRow = (i) => `<li>
      <span class="item-label">${esc(i.note || "Sans note")}
        <span class="muted"> · créée le ${esc(shortDate(i.created_at))}</span></span>
      ${i.used_at ? `<span class="ok">✓ utilisée par ${esc(i.used_by_email || "un compte supprimé")}</span>`
        : new Date(i.expires_at) < new Date() ? `<span class="muted">expirée</span>`
        : `<span class="muted">valable jusqu'au ${esc(shortDate(i.expires_at))}</span>
           <button class="remove" data-revoke="${i.id}" title="Annuler ce code" aria-label="Annuler">✕</button>`}</li>`;
  const eventRow = (a) => `<tr>
      <td style="white-space:nowrap">${esc(shortDateTime(a.created_at))}</td>
      <td>${esc(audit.labels[a.event] || a.event)}${a.detail ? `<div class="muted" style="font-size:12px">${esc(a.detail)}</div>` : ""}</td>
      <td>${esc(a.user_email || "-")}${a.actor_email && a.actor_email !== a.user_email
        ? `<div class="muted" style="font-size:12px">par ${esc(a.actor_email)}</div>` : ""}</td>
      <td class="muted">${esc(a.ip || "")}</td></tr>`;
  const pending = requests.requests.filter((r) => r.status === "nouvelle");
  const handled = requests.requests.filter((r) => r.status !== "nouvelle");
  const requestCard = (r) => `<div class="request-card">
      <div class="who"><b>${esc(r.name)}</b> · <a href="mailto:${esc(r.email)}">${esc(r.email)}</a>
        ${r.has_account ? `<span class="badge" title="Cette adresse a déjà un compte">a déjà un compte</span>` : ""}
        <div class="muted" style="font-size:12.5px">${esc(requests.profiles[r.profile] || r.profile)}${r.organization
          ? ` · ${esc(r.organization)}` : ""}${r.country ? ` · ${esc(r.country)}` : ""} · le ${esc(shortDateTime(r.created_at))}</div>
        ${r.message ? `<p class="msg">${esc(r.message)}</p>` : ""}</div>
      <div class="actions"><button type="button" class="primary compact" data-accept="${r.id}">Inviter</button>
        <button type="button" class="compact" data-decline="${r.id}" data-name="${esc(r.name)}">Refuser</button></div></div>`;
  const handledRow = (r) => `<li><span class="item-label">${esc(r.name)} <span class="muted">· ${esc(r.email)}</span></span>
      <span class="${r.status === "invitee" ? "ok" : "muted"}">${r.status === "invitee" ? "✓ invitée" : "refusée"}
        le ${esc(shortDate(r.handled_at))}</span></li>`;
  const active = users.filter((u) => !u.disabled_at).length;
  $("#main").innerHTML = `<div class="page">${mobileTop()}<div class="col wide">
    ${pageHead("Administration", `${users.length} compte(s), dont ${active} actif(s). Vous voyez l'activité des comptes,
      jamais le contenu de leurs projets.`)}
    ${renderServiceStatus(status)}
    <section class="panel section-gap">
      <h2>Demandes d'accès${pending.length ? ` <span class="badge admin">${pending.length} à traiter</span>` : ""}</h2>
      <p class="muted" style="margin:0 0 10px;font-size:13px">Envoyées depuis la page d'accueil. « Inviter » crée un code et
        ${requests.email_enabled ? "envoie à la personne un lien d'inscription par e-mail"
          : "affiche un lien d'inscription à lui transmettre (l'envoi d'e-mails n'est pas configuré)"}.</p>
      <div id="request-link"></div>
      ${pending.map(requestCard).join("") || emptyState("Aucune demande en attente.")}
      ${handled.length ? `<details style="margin-top:10px"><summary class="muted" style="font-size:13px">Demandes traitées
        (${handled.length}, effacées au bout de 90 jours)</summary><ul class="task-list">${handled.map(handledRow).join("")}</ul></details>` : ""}
    </section>
    <section class="panel section-gap">
      <h2>Comptes</h2>
      <div class="table-scroll"><table class="admin cards">
        <thead><tr><th>Compte</th><th>Projets</th><th>Pages</th><th title="Requêtes à l'IA aujourd'hui">IA auj.</th>
          <th>Sessions</th><th></th></tr></thead>
        <tbody>${users.map(userRow).join("")}</tbody></table></div>
      <div id="admin-link"></div>
    </section>
    <section class="panel section-gap">
      <h2>Invitations</h2>
      <p class="muted" style="margin:0;font-size:13px">Un code par personne, à usage unique, valable 14 jours.
        Il n'est affiché qu'une fois : copiez-le et envoyez-le.</p>
      <div class="field-row">
        <input id="invite-note" maxlength="200" placeholder="Pour qui ? (ex. : Cabinet Alami)">
        <button type="button" class="primary" id="invite-create">Créer un code</button>
      </div>
      <div id="invite-new"></div>
      <ul class="task-list">${invitations.map(invitationRow).join("") || `<li>${emptyState("Aucune invitation pour l'instant.")}</li>`}</ul>
    </section>
    <section class="panel section-gap">
      <h2>Journal de sécurité <span class="muted" style="text-transform:none;letter-spacing:0">· 200 derniers événements, gardés un an</span></h2>
      ${audit.events.length ? `<div class="table-scroll"><table class="admin">
        <thead><tr><th>Date</th><th>Événement</th><th>Compte</th><th>Adresse IP</th></tr></thead>
        <tbody>${audit.events.map(eventRow).join("")}</tbody></table></div>` : emptyState("Aucun événement pour l'instant.")}
    </section></div></div>`;

  $("#invite-create").onclick = async () => {
    const note = $("#invite-note");
    try {
      const created = await api("/api/admin/invitations", {method: "POST", json: {note: note.value}});
      await renderAdmin();
      $("#invite-new").innerHTML = `<div class="invite-code"><span>${esc(created.code)}</span>
        <button type="button" id="invite-copy">Copier</button></div>`;
      $("#invite-copy").onclick = () => navigator.clipboard?.writeText(created.code).then(() => showNotice("Code copié."));
    } catch (error) { showError(error.message); }
  };
  $("#main").onclick = async (e) => {
    const data = e.target.dataset || {};
    try {
      if (data.accept) {
        e.target.disabled = true;
        const result = await api(`/api/admin/access-requests/${data.accept}/invite`, {method: "POST"});
        await renderAdmin();
        if (result.emailed) return showNotice(`Invitation envoyée à ${result.email}.`);
        $("#request-link").innerHTML = `<p style="font-size:13px;margin:0 0 6px">L'e-mail n'est pas parti : transmets ce lien
          d'inscription à ${esc(result.email)}. Il n'est affiché qu'une fois, valable 14 jours :</p>
          <div class="invite-code link-code"><span>${esc(result.link)}</span>
          <button type="button" id="request-copy">Copier</button></div>`;
        $("#request-copy").onclick = () => navigator.clipboard?.writeText(result.link).then(() => showNotice("Lien copié."));
        return;
      }
      if (data.decline) {
        if (!confirm(`Refuser la demande de ${data.name} ? Aucun e-mail ne lui est envoyé.`)) return;
        await api(`/api/admin/access-requests/${data.decline}/decline`, {method: "POST"});
        return renderAdmin();
      }
      if (data.revoke) {
        if (!confirm("Annuler ce code d'invitation ?")) return;
        await api(`/api/admin/invitations/${data.revoke}`, {method: "DELETE"});
        return renderAdmin();
      }
      if (data.disable) {
        if (!confirm(`Désactiver le compte ${data.email} ? Il sera déconnecté partout et ne pourra plus se connecter. `
          + "Ses données sont gardées : vous pourrez le réactiver.")) return;
        await api(`/api/admin/users/${data.disable}/disable`, {method: "POST"});
        showNotice("Compte désactivé.");
        return renderAdmin();
      }
      if (data.enable) {
        await api(`/api/admin/users/${data.enable}/enable`, {method: "POST"});
        showNotice("Compte réactivé.");
        return renderAdmin();
      }
      if (data.resetLink) {
        const result = await api(`/api/admin/users/${data.resetLink}/reset-link`, {method: "POST"});
        $("#admin-link").innerHTML = `<p style="font-size:13px;margin:12px 0 6px">Lien à transmettre à la personne, par
          un canal sûr. Valable ${result.valid_hours} heure, une seule fois :</p>
          <div class="invite-code link-code"><span>${esc(result.link)}</span>
          <button type="button" id="link-copy">Copier</button></div>`;
        $("#link-copy").onclick = () => navigator.clipboard?.writeText(result.link).then(() => showNotice("Lien copié."));
      }
    } catch (error) { showError(error.message); }
  };
}

// --- Démarrage ---------------------------------------------------------------
async function startApp() {
  // Arrivée par le lien « mot de passe oublié » (#/reset/<jeton>) : écran du nouveau mot de passe.
  const reset = location.hash.match(/^#\/reset\/([\w-]+)/);
  if (reset) {
    resetToken = reset[1];
    setAuthMode("reset");
    return showLogin();
  }
  // Lien d'invitation (#/inscription/<code>) : écran d'inscription, code déjà rempli.
  const signup = location.hash.match(/^#\/inscription(?:\/([\w-]+))?/);
  if (signup) {
    history.replaceState(null, "", location.pathname);  // le code ne reste pas dans l'adresse
    setAuthMode("signup");
    if (signup[1]) $("#auth-form").elements.invitation.value = decodeURIComponent(signup[1]);
    await showLogin();
    return $("#auth-form").elements[signup[1] ? "email" : "invitation"].focus();
  }
  try {
    state.meta = state.meta || await api("/api/meta");
    state.me = await api("/api/me");
  } catch (error) {
    if (error.status === 401) return;  // l'écran de connexion est déjà affiché
    $("#main").innerHTML = `<div class="error-box">Impossible de joindre le serveur : ${esc(error.message)}</div>`;
    return;
  }
  renderAccountBox();
  state.project = null; state.proposals = {};
  try { await loadProjects(); } catch (error) { return showError(error.message); }
  render();
}
startApp();
