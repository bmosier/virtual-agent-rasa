// assistant.example.internal -- chat client for the Rasa assistant.
//
// A SEPARATE FILE, not an inline <script>, and that is forced by the CSP on
// this route: `script-src 'self'` blocks inline execution outright, so the page
// rendered perfectly and did nothing at all. The console said so and nothing
// else did -- no failed request, no error bubble, just an empty log.
//
// The fix is this file rather than 'unsafe-inline' or a sha256 hash: the hash
// has to be regenerated on every edit, and unsafe-inline gives up the
// protection the directive exists for. Styles stay inline deliberately --
// style-src allows 'unsafe-inline' because a stylesheet cannot exfiltrate.

(function () {
  "use strict";

  var ENDPOINT = "/webhooks/rest/webhook";

  var log = document.getElementById("log");
  var form = document.getElementById("composer");
  var input = document.getElementById("input");
  var send = document.getElementById("send");

  // A stable sender id per browser, so a reload continues the same
  // conversation rather than starting a new one. This is also what makes the
  // Postgres tracker store observable -- with a fresh id every load, every
  // conversation would look one turn long.
  var sender;
  try {
    sender = localStorage.getItem("va-sender");
    if (!sender) {
      sender = "web-" + Math.random().toString(36).slice(2, 10);
      localStorage.setItem("va-sender", sender);
    }
  } catch (e) {
    // Private windows and blocked site data both throw here. A per-load id is
    // a worse experience, not a broken one.
    sender = "web-" + Math.random().toString(36).slice(2, 10);
  }

  function bubble(text, cls) {
    var el = document.createElement("div");
    el.className = "msg " + cls;
    // textContent, never innerHTML. These strings come back from the action
    // server and can carry a guest name or a free-text reason someone typed.
    el.textContent = text;
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
    return el;
  }

  function buttonRow(buttons) {
    var row = document.createElement("div");
    row.className = "buttons";
    buttons.forEach(function (b) {
      var el = document.createElement("button");
      el.type = "button";
      el.textContent = b.title;
      el.addEventListener("click", function () {
        row.remove();
        say(b.payload, b.title);
      });
      row.appendChild(el);
    });
    log.appendChild(row);
    log.scrollTop = log.scrollHeight;
  }

  function say(payload, display) {
    bubble(display || payload, "user");
    input.value = "";
    send.disabled = true;

    var pending = bubble("…", "bot typing");

    fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sender: sender, message: payload })
    })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (messages) {
        pending.remove();
        if (!messages || !messages.length) {
          bubble("(no reply — the assistant had nothing to say)", "err");
          return;
        }
        messages.forEach(function (m) {
          if (m.text) bubble(m.text, "bot");
          if (m.buttons && m.buttons.length) buttonRow(m.buttons);
        });
      })
      .catch(function (err) {
        pending.remove();
        // Name the failure. An assistant that cannot be reached and an
        // assistant with no answer are different states.
        bubble(
          "Couldn't reach the assistant (" + err.message + ").\n" +
          "The Rasa service may be down — check the container status on your host.",
          "err"
        );
      })
      .finally(function () {
        send.disabled = false;
        input.focus();
      });
  }

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var text = input.value.trim();
    if (text) say(text);
  });

  input.focus();
  say("/greet", "hello");
})();
