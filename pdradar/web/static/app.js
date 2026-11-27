/* Client behaviour for the live dashboard.
 *
 * Three jobs, no framework and no WebSocket:
 *
 *  1. Cold start. The first visitor sees synthetic demo data while the
 *     worldwide run is still going. A slow poll swaps in the real thing as
 *     soon as it lands, so nobody has to know to press reload.
 *  2. "Demand near me". Ask the browser for coordinates, post them, swap in
 *     whatever comes back. The reverse geocoding is the server's job.
 *  3. Not letting an impatient user turn one click into ten requests.
 */
(function () {
  "use strict";

  var POLL_INTERVAL_MS = 7000;
  /* Client-side cooldown on top of the server's per-geo cache. The cache
   * already prevents duplicate fetches; this prevents the pointless round
   * trips, and makes the button feel deliberate rather than broken. */
  var COOLDOWN_MS = 10000;

  var body = document.getElementById("dashboard-body");
  var nearMeButton = document.getElementById("near-me");
  var backButton = document.getElementById("back-worldwide");
  var errorBox = document.getElementById("near-me-error");
  var prefixEl = document.getElementById("scope-prefix");
  var nameEl = document.getElementById("scope-name");
  var label = nearMeButton
    ? nearMeButton.querySelector(".btn-label")
    : null;

  var inFlight = false;
  var currentRunId = null;

  /* --- rendering -------------------------------------------------------- */

  /* Scripts inserted through innerHTML are inert by specification, and every
   * chart arrives as a <div> plus a Plotly call. Re-creating each node is
   * what actually runs them. */
  function runInlineScripts(root) {
    var scripts = root.querySelectorAll("script");
    for (var i = 0; i < scripts.length; i++) {
      var original = scripts[i];
      var replacement = document.createElement("script");
      for (var a = 0; a < original.attributes.length; a++) {
        var attr = original.attributes[a];
        replacement.setAttribute(attr.name, attr.value);
      }
      replacement.textContent = original.textContent;
      original.parentNode.replaceChild(replacement, original);
    }
  }

  /* Plotly attaches listeners and WebGL contexts to its containers. Purging
   * before the nodes are discarded keeps a long-lived tab from accumulating
   * them across region switches. */
  function purgeCharts() {
    if (!window.Plotly || !body) return;
    var plots = body.querySelectorAll(".js-plotly-plot");
    for (var i = 0; i < plots.length; i++) {
      try {
        window.Plotly.purge(plots[i]);
      } catch (err) {
        /* A chart that never initialised is not worth failing the swap for. */
      }
    }
  }

  function applySnapshot(payload) {
    if (!payload || !payload.html || !body) return;
    purgeCharts();
    body.innerHTML = payload.html;
    runInlineScripts(body);

    if (prefixEl) prefixEl.textContent = payload.heading_prefix || "Demand";
    if (nameEl) nameEl.textContent = payload.heading_name || "worldwide";
    if (payload.scope) document.title = "Product Demand Radar — " + payload.scope;
    if (backButton) backButton.hidden = !payload.geo;

    currentRunId = payload.run_id || currentRunId;
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  function clearError() {
    if (errorBox) errorBox.hidden = true;
  }

  /* --- button state ----------------------------------------------------- */

  function setBusy(busy, busyLabel) {
    inFlight = busy;
    if (!nearMeButton) return;
    nearMeButton.disabled = busy;
    nearMeButton.classList.toggle("is-busy", busy);
    if (label) label.textContent = busy ? busyLabel : "Demand near me";
  }

  function startCooldown() {
    if (!nearMeButton) return;
    nearMeButton.disabled = true;
    window.setTimeout(function () {
      if (!inFlight) nearMeButton.disabled = false;
    }, COOLDOWN_MS);
  }

  function disablePermanently(reason) {
    if (!nearMeButton) return;
    nearMeButton.disabled = true;
    nearMeButton.title = reason;
    nearMeButton.setAttribute("aria-disabled", "true");
  }

  /* --- near me ---------------------------------------------------------- */

  function geolocationMessage(error) {
    switch (error && error.code) {
      case 1:
        return (
          "Location permission was denied, so the worldwide view is still " +
          "shown. Allow location access in your browser to try again."
        );
      case 2:
        return "Your location could not be determined right now. Please try again.";
      case 3:
        return "Finding your location timed out. Please try again.";
      default:
        return "Could not read your location, so the worldwide view is still shown.";
    }
  }

  function requestNearMe(position) {
    setBusy(true, "Finding demand near you…");
    fetch("/api/near-me", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        lat: position.coords.latitude,
        lon: position.coords.longitude,
      }),
    })
      .then(function (response) {
        return response.json().then(function (data) {
          if (!response.ok) {
            throw new Error(data.detail || "Could not load data for your region.");
          }
          return data;
        });
      })
      .then(function (payload) {
        clearError();
        applySnapshot(payload);
      })
      .catch(function (err) {
        showError(err.message || "Could not load data for your region.");
      })
      .finally(function () {
        setBusy(false);
        startCooldown();
      });
  }

  function onNearMeClick() {
    if (inFlight) return;
    clearError();
    setBusy(true, "Locating…");
    navigator.geolocation.getCurrentPosition(
      function (position) {
        requestNearMe(position);
      },
      function (error) {
        setBusy(false);
        startCooldown();
        showError(geolocationMessage(error));
      },
      { enableHighAccuracy: false, timeout: 15000, maximumAge: 600000 }
    );
  }

  if (nearMeButton) {
    if (!navigator.geolocation) {
      disablePermanently(
        "This browser does not support location sharing, so demand near you " +
          "cannot be looked up."
      );
    } else if (!window.isSecureContext) {
      /* Browsers only expose geolocation over HTTPS (localhost aside), so
       * say why instead of letting the click fail silently. */
      disablePermanently(
        "Location sharing needs a secure (HTTPS) connection, so demand near " +
          "you cannot be looked up here."
      );
    } else {
      nearMeButton.addEventListener("click", onNearMeClick);
    }
  }

  if (backButton) {
    backButton.addEventListener("click", function () {
      backButton.disabled = true;
      fetch("/api/snapshot?geo=")
        .then(function (r) { return r.json(); })
        .then(function (payload) {
          clearError();
          applySnapshot(payload);
        })
        .catch(function () {
          showError("Could not switch back to the worldwide view.");
        })
        .finally(function () {
          backButton.disabled = false;
        });
    });
  }

  /* --- cold-start polling ----------------------------------------------- */

  if (window.PDR_POLL_FOR_LIVE) {
    var timer = window.setInterval(function () {
      fetch("/api/status")
        .then(function (r) { return r.json(); })
        .then(function (status) {
          if (!status.has_live_data || !status.snapshot) return;
          if (status.snapshot.run_id === currentRunId) return;
          window.clearInterval(timer);
          return fetch("/api/snapshot?geo=")
            .then(function (r) { return r.json(); })
            .then(applySnapshot);
        })
        .catch(function () {
          /* A failed poll is not worth surfacing: the next one is 7s away,
           * and the page is showing usable example data meanwhile. */
        });
    }, POLL_INTERVAL_MS);
  }
})();
