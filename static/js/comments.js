// Comentários anônimos — conversa com comments/server.py via /api/comments
(function () {
  "use strict";

  var root = document.getElementById("comments");
  if (!root) return;

  var slug = root.dataset.slug;
  var api = "/api/comments";
  var list = root.querySelector(".comments-list");
  var form = root.querySelector("form");
  var status = root.querySelector(".comments-status");
  var button = form.querySelector("button");

  function setStatus(msg, isError) {
    status.textContent = msg || "";
    status.className = "comments-status" + (isError ? " error" : "");
  }

  function fmtDate(ts) {
    var d = new Date(ts * 1000);
    var p = function (n) { return String(n).padStart(2, "0"); };
    return p(d.getDate()) + "-" + p(d.getMonth() + 1) + "-" + d.getFullYear() +
      " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }

  // Sempre textContent: o texto do usuário nunca é interpretado como HTML.
  function render(c) {
    var li = document.createElement("li");
    li.className = "comment";
    li.id = "comment-" + c.id;

    var head = document.createElement("div");
    head.className = "comment-meta";
    var name = document.createElement("strong");
    name.textContent = c.name;
    var time = document.createElement("time");
    time.textContent = " • " + fmtDate(c.created_at);
    head.appendChild(name);
    head.appendChild(time);

    var body = document.createElement("p");
    body.className = "comment-text";
    body.textContent = c.text;

    li.appendChild(head);
    li.appendChild(body);
    list.appendChild(li);
  }

  function updateEmpty() {
    var empty = root.querySelector(".comments-empty");
    empty.hidden = list.children.length > 0;
  }

  fetch(api + "?slug=" + encodeURIComponent(slug))
    .then(function (r) { if (!r.ok) throw new Error(); return r.json(); })
    .then(function (data) {
      data.comments.forEach(render);
      form.elements.token.value = data.token;
      form.hidden = false;
      updateEmpty();
    })
    .catch(function () {
      setStatus("Comentários indisponíveis no momento.", true);
    });

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    button.disabled = true;
    setStatus("Enviando...");

    fetch(api, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        slug: slug,
        name: form.elements.name.value,
        text: form.elements.text.value,
        website: form.elements.website.value,
        token: form.elements.token.value
      })
    })
      .then(function (r) {
        return r.json().then(function (data) { return { ok: r.ok, data: data }; });
      })
      .then(function (res) {
        if (!res.ok) throw new Error(res.data.error || "Erro ao enviar.");
        render(res.data);
        updateEmpty();
        form.elements.text.value = "";
        setStatus("Comentário publicado!");
      })
      .catch(function (err) {
        setStatus(err.message || "Erro ao enviar.", true);
      })
      .finally(function () {
        button.disabled = false;
      });
  });
})();
