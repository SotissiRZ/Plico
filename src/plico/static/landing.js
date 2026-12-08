// Plico : script de la page (servi à part : la politique de sécurité interdit tout script écrit dans la page).
// Ancien lien de l'application (#/p/…, #/reset/…, e-mails de rappel) : on l'ouvre dans l'application.
if (location.hash.startsWith("#/")) location.replace("/app" + location.hash);

document.getElementById("year").textContent = new Date().getFullYear();

// Déjà connecté : le bouton mène à l'application sous son vrai nom.
fetch("/api/me").then((response) => {
  if (response.ok) document.getElementById("login-link").textContent = "Ouvrir l'application";
}).catch(() => {});

const header = document.querySelector("header.top");
const toggle = document.querySelector(".menu-toggle");
addEventListener("scroll", () => header.classList.toggle("scrolled", scrollY > 8), {passive: true});
toggle.addEventListener("click", () => {
  const open = header.classList.toggle("open");
  toggle.setAttribute("aria-expanded", String(open));
  toggle.setAttribute("aria-label", open ? "Fermer le menu" : "Ouvrir le menu");
});
header.querySelectorAll("nav a, .actions a").forEach((a) => a.addEventListener("click", () => {
  header.classList.remove("open");
  toggle.setAttribute("aria-expanded", "false");
}));

// Demande d'accès : vérifiée ici pour des messages clairs, puis par le serveur.
const form = document.getElementById("request-form");
const errorBox = document.getElementById("request-error");
const showError = (message, field) => {
  errorBox.textContent = message;
  errorBox.classList.add("on");
  if (field) form.elements[field].focus();
};
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  errorBox.classList.remove("on");
  const data = Object.fromEntries(new FormData(form));
  if ((data.name || "").trim().length < 2) return showError("Indiquez votre nom.", "name");
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test((data.email || "").trim())) return showError("Indiquez une adresse e-mail valide.", "email");
  if (!data.accept_privacy) return showError("Acceptez la politique de confidentialité pour envoyer la demande.", "accept_privacy");
  const button = document.getElementById("request-submit");
  button.disabled = true;
  button.textContent = "Envoi…";
  try {
    const response = await fetch("/api/access-requests", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...data, name: data.name.trim(), email: data.email.trim(), accept_privacy: true}),
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.detail || "La demande n'a pas pu être envoyée. Réessayez dans un instant.");
    }
    document.getElementById("sent-email").textContent = data.email.trim();
    document.getElementById("request-area").hidden = true;
    document.getElementById("request-sent").classList.add("on");
  } catch (error) {
    showError(error.message === "Failed to fetch" ? "Connexion impossible. Vérifiez votre réseau et réessayez." : error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Envoyer ma demande";
  }
});
