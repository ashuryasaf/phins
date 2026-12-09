/**
 * PHINS Login with OTP and CAPTCHA Security
 * Enhanced login flow with:
 * - CAPTCHA verification (bot protection)
 * - OTP verification for new devices
 * - Device trust management
 * - Retry logic for transient network failures
 */

document.addEventListener('DOMContentLoaded', function () {
  const form = document.getElementById('login-form');
  const msg = document.getElementById('login-msg');
  const submitBtn = document.getElementById('submit-btn');
  
  // Sections
  const credentialsSection = document.getElementById('credentials-section');
  const otpSection = document.getElementById('otp-section');
  const captchaSection = document.getElementById('captcha-section');
  
  // Step indicators
  const step1 = document.getElementById('step-1');
  const step2 = document.getElementById('step-2');
  const step3 = document.getElementById('step-3');
  
  // CAPTCHA elements
  const captchaQuestion = document.getElementById('captcha-question');
  const captchaAnswer = document.getElementById('captcha-answer');
  const captchaId = document.getElementById('captcha-id');
  const captchaRefreshBtn = document.getElementById('captcha-refresh');
  const captchaKind = document.getElementById('captcha-kind');
  const captchaOptions = document.getElementById('captcha-options');
  const captchaHint = document.getElementById('captcha-hint');
  const CAPTCHA_KIND_LABELS = {
    math: 'Quick sum',
    steps: 'Two-step sum',
    sequence: 'What comes next',
    compare: 'Compare the numbers',
    pattern: 'Spot the pattern',
    fact: 'Everyday question',
    count: 'Letter count'
  };
  var CAPTCHA_OPTION_HE = {
    blue: 'כחול',
    green: 'ירוק',
    red: 'אדום',
    yellow: 'צהוב',
    three: 'שלוש',
    four: 'ארבע',
    five: 'חמש',
    six: 'שש',
    seven: 'שבע',
    eight: 'שמונה',
    ten: 'עשר',
    eleven: 'אחת עשרה',
    twelve: 'שתים עשרה',
    two: 'שתיים',
    paris: 'פריז',
    london: 'לונדון',
    rome: 'רומא',
    berlin: 'ברלין',
    earth: 'כדור הארץ',
    mars: 'מאדים',
    venus: 'נוגה',
    jupiter: 'צדק',
    'twenty-four': 'עשרים וארבע',
    'forty-eight': 'ארבעים ושמונה',
    cold: 'קר',
    warm: 'חם',
    wet: 'רטוב',
    bright: 'בהיר',
    tuesday: 'יום שלישי',
    wednesday: 'יום רביעי',
    friday: 'יום שישי',
    sunday: 'יום ראשון',
    sixty: 'שישים',
    thirty: 'שלושים',
    forty: 'ארבעים',
    ninety: 'תשעים',
    'one hundred': 'מאה',
    fifty: 'חמישים',
    'one thousand': 'אלף'
  };
  
  // OTP elements
  const otpDigits = document.querySelectorAll('.otp-digit');
  const otpEmail = document.getElementById('otp-email');
  const verificationId = document.getElementById('verification-id');
  const resendOtp = document.getElementById('resend-otp');
  const resendTimer = document.getElementById('resend-timer');
  const trustDevice = document.getElementById('trust-device');
  
  // State
  var currentStep = 1; // 1: credentials+captcha, 2: otp, 3: complete
  var resendCountdown = 0;
  var resendInterval = null;
  var pendingLoginData = null;
  var localCaptchaAnswer = null;
  var otpVerifyInFlight = false;
  var captchaVerifiedToken = null;
  var captchaExpiryTimer = null;
  var LOCAL_CAPTCHA_FLAG = ['__', 'local', '__'].join('');
  
  function safeStorageSet(storage, key, value) {
    try {
      storage.setItem(key, value);
      return true;
    } catch (err) {
      console.warn('Storage set failed (' + key + '):', err);
      return false;
    }
  }

  function fetchWithTimeout(url, options, timeoutMs) {
    timeoutMs = timeoutMs || 30000;
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, timeoutMs);
    options = options || {};
    options.signal = controller.signal;
    return fetch(url, options).finally(function () { clearTimeout(timer); });
  }

  function fetchWithRetry(url, options, timeoutMs, maxRetries) {
    maxRetries = maxRetries || 2;
    timeoutMs = timeoutMs || 30000;
    var attempt = 0;

    function tryOnce() {
      attempt++;
      return fetchWithTimeout(url, Object.assign({}, options), timeoutMs)
        .then(function (response) {
          if (response.status >= 500 && attempt <= maxRetries) {
            return delay(1000 * attempt).then(tryOnce);
          }
          return response;
        })
        .catch(function (err) {
          if (attempt <= maxRetries && (err.name === 'AbortError' || err.name === 'TypeError')) {
            return delay(1000 * attempt).then(tryOnce);
          }
          throw err;
        });
    }

    return tryOnce();
  }

  function delay(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  function captchaLanguage() {
    try {
      var requested = new URLSearchParams(window.location.search).get('lang');
      if (requested === 'he' || requested === 'en') return requested;
      if (window.PhinsI18n && (window.PhinsI18n.lang === 'he' || window.PhinsI18n.lang === 'en')) {
        return window.PhinsI18n.lang;
      }
      return window.localStorage.getItem('phins_language') === 'he' ? 'he' : 'en';
    } catch (err) {
      return 'en';
    }
  }

  function applyCaptchaDirection() {
    if (!captchaSection) return;
    var rtl = captchaLanguage() === 'he';
    var dir = rtl ? 'rtl' : 'ltr';
    var lang = rtl ? 'he' : 'en';
    captchaSection.setAttribute('dir', dir);
    captchaSection.setAttribute('lang', lang);
    if (captchaOptions) captchaOptions.setAttribute('dir', dir);
    if (captchaQuestion) captchaQuestion.setAttribute('dir', dir);
  }

  function captchaOptionLabel(value) {
    var text = String(value);
    if (/^\d+$/.test(text)) return text;
    if (captchaLanguage() === 'he' && CAPTCHA_OPTION_HE[text]) return CAPTCHA_OPTION_HE[text];
    return text.charAt(0).toUpperCase() + text.slice(1);
  }

  function numericCaptchaOptions(answer) {
    var target = parseInt(answer, 10);
    var chosen = {};
    chosen[target] = true;
    var guard = 0;
    while (Object.keys(chosen).length < 4 && guard < 30) {
      guard++;
      var delta = Math.floor(Math.random() * 9) + 1;
      var candidate = Math.random() < 0.5 ? target + delta : target - delta;
      if (candidate >= 0) chosen[candidate] = true;
    }
    var bump = 1;
    while (Object.keys(chosen).length < 4) {
      chosen[target + bump] = true;
      bump++;
    }
    var pool = Object.keys(chosen);
    for (var i = pool.length - 1; i > 0; i--) {
      var swap = Math.floor(Math.random() * (i + 1));
      var hold = pool[i];
      pool[i] = pool[swap];
      pool[swap] = hold;
    }
    return pool;
  }

  function setCaptchaChoiceMode(enabled) {
    if (!captchaSection) return;
    captchaSection.classList.toggle('is-choice', enabled);
    if (captchaHint) captchaHint.hidden = !enabled;
    if (enabled) {
      captchaAnswer.setAttribute('tabindex', '-1');
      captchaAnswer.setAttribute('aria-hidden', 'true');
    } else {
      captchaAnswer.removeAttribute('tabindex');
      captchaAnswer.removeAttribute('aria-hidden');
    }
  }

  function clearCaptchaOptions() {
    if (captchaOptions) {
      captchaOptions.innerHTML = '';
      captchaOptions.hidden = true;
    }
    if (captchaKind) {
      captchaKind.textContent = '';
      captchaKind.hidden = true;
    }
    setCaptchaChoiceMode(false);
  }

  function selectCaptchaOption(button) {
    if (!button || !captchaOptions) return;
    var buttons = captchaOptions.querySelectorAll('.captcha-option');
    for (var i = 0; i < buttons.length; i++) {
      var selected = buttons[i] === button;
      buttons[i].classList.toggle('selected', selected);
      buttons[i].setAttribute('aria-checked', selected ? 'true' : 'false');
    }
    captchaAnswer.value = button.getAttribute('data-value') || '';
    captchaSection.classList.remove('captcha-shake');
  }

  function renderCaptchaOptions(options) {
    if (!captchaOptions) return;
    captchaOptions.innerHTML = '';
    var list = Array.isArray(options) ? options.filter(function (item) {
      return item !== null && item !== undefined && String(item) !== '';
    }) : [];
    if (list.length < 2) {
      captchaOptions.hidden = true;
      setCaptchaChoiceMode(false);
      return;
    }
    list.forEach(function (option, index) {
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'captcha-option';
      button.setAttribute('role', 'radio');
      button.setAttribute('aria-checked', 'false');
      button.tabIndex = index === 0 ? 0 : -1;
      button.setAttribute('data-value', String(option));
      button.textContent = captchaOptionLabel(option);
      button.style.animationDelay = (index * 45) + 'ms';
      button.addEventListener('click', function () { selectCaptchaOption(button); });
      captchaOptions.appendChild(button);
    });
    captchaOptions.hidden = false;
    setCaptchaChoiceMode(true);
  }

  function renderCaptchaPrompt(prompt) {
    prompt = prompt || {};
    applyCaptchaDirection();
    captchaQuestion.classList.remove('loading');
    captchaQuestion.textContent = prompt.question || '';
    captchaQuestion.title = prompt.title || '';
    if (captchaKind) {
      var label = CAPTCHA_KIND_LABELS[prompt.kind] || '';
      captchaKind.textContent = label;
      captchaKind.hidden = !label;
    }
    renderCaptchaOptions(prompt.options);
  }

  function generateLocalCaptchaChallenge() {
    var roll = Math.floor(Math.random() * 3);
    if (roll === 0) {
      var start = Math.floor(Math.random() * 8) + 1;
      var step = Math.floor(Math.random() * 3) + 1;
      var series = [start, start + step, start + step * 2, start + step * 3];
      var next = start + step * 4;
      return {
        question: 'What comes next: ' + series.join(', ') + ', ?',
        answer: String(next),
        options: numericCaptchaOptions(next),
        kind: 'sequence'
      };
    }
    if (roll === 1) {
      var pool = [];
      while (pool.length < 4) {
        var candidate = Math.floor(Math.random() * 40) + 1;
        if (pool.indexOf(candidate) === -1) pool.push(candidate);
      }
      var largest = Math.max.apply(null, pool);
      for (var i = pool.length - 1; i > 0; i--) {
        var swap = Math.floor(Math.random() * (i + 1));
        var hold = pool[i];
        pool[i] = pool[swap];
        pool[swap] = hold;
      }
      return {
        question: 'Which number is the largest: ' + pool.join(', ') + '?',
        answer: String(largest),
        options: pool.map(String),
        kind: 'compare'
      };
    }
    var a = Math.floor(Math.random() * 20) + 10;
    var b = Math.floor(Math.random() * 15) + 5;
    var ops = [
      { symbol: '+', fn: function (x, y) { return x + y; } },
      { symbol: '-', fn: function (x, y) { return x - y; } },
      { symbol: 'x', fn: function (x, y) { return x * y; } }
    ];
    var op = ops[Math.floor(Math.random() * ops.length)];
    if (op.symbol === '-' && b > a) { var tmp = a; a = b; b = tmp; }
    if (op.symbol === 'x') { a = Math.floor(Math.random() * 9) + 2; b = Math.floor(Math.random() * 9) + 2; }
    var answer = op.fn(a, b);
    return {
      question: 'What is ' + a + ' ' + op.symbol + ' ' + b + '?',
      answer: String(answer),
      options: numericCaptchaOptions(answer),
      kind: 'math'
    };
  }

  function showLocalCaptcha(message) {
    var localChallenge = generateLocalCaptchaChallenge();
    localCaptchaAnswer = localChallenge.answer;
    captchaVerifiedToken = null;
    captchaAnswer.value = '';
    captchaId.value = '';
    captchaSection.classList.remove('captcha-shake');
    renderCaptchaPrompt({
      question: localChallenge.question,
      options: localChallenge.options,
      kind: localChallenge.kind,
      title: message || 'Using built-in verification'
    });
    captchaSection.style.display = '';
  }
  
  function getDeviceFingerprint() {
    var canvas = document.createElement('canvas');
    var ctx = canvas.getContext('2d');
    ctx.textBaseline = 'top';
    ctx.font = '14px Arial';
    ctx.fillText('PHINS fingerprint', 2, 2);
    var canvasData = canvas.toDataURL();
    
    var data = [
      navigator.userAgent,
      navigator.language,
      screen.width + 'x' + screen.height,
      new Date().getTimezoneOffset(),
      canvasData.substring(0, 50)
    ].join('|');
    
    var hash = 0;
    for (var i = 0; i < data.length; i++) {
      var char = data.charCodeAt(i);
      hash = ((hash << 5) - hash) + char;
      hash = hash & hash;
    }
    return Math.abs(hash).toString(16);
  }

  function startCaptchaExpiryTimer(expiresAt) {
    if (captchaExpiryTimer) clearInterval(captchaExpiryTimer);
    if (!expiresAt) return;

    var expiryDate = new Date(expiresAt);
    captchaExpiryTimer = setInterval(function () {
      var remaining = Math.max(0, Math.floor((expiryDate - Date.now()) / 1000));
      if (remaining <= 0) {
        clearInterval(captchaExpiryTimer);
        captchaExpiryTimer = null;
        loadCaptcha();
      }
    }, 10000);
  }
  
  async function loadCaptcha() {
    localCaptchaAnswer = null;
    captchaVerifiedToken = null;
    captchaAnswer.value = '';
    captchaId.value = '';
    applyCaptchaDirection();
    captchaQuestion.textContent = 'Loading verification...';
    captchaQuestion.title = '';
    captchaQuestion.classList.add('loading');
    captchaSection.classList.remove('captcha-shake');
    clearCaptchaOptions();
    captchaSection.style.display = '';
    if (captchaExpiryTimer) { clearInterval(captchaExpiryTimer); captchaExpiryTimer = null; }

    try {
      var response = await fetchWithRetry('/api/security/captcha', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'login' })
      }, 15000, 2);
      var data = await response.json();
      
      if (response.ok && data.success && data.challenge) {
        captchaId.value = data.challenge.challenge_id;
        if (data.challenge.challenge_type === 'simple') {
          renderCaptchaPrompt({
            question: data.challenge.challenge_question,
            options: data.challenge.options,
            kind: data.challenge.challenge_kind
          });
        } else {
          showLocalCaptcha('Advanced CAPTCHA fallback is active');
        }
        if (data.challenge.expires_at) {
          startCaptchaExpiryTimer(data.challenge.expires_at);
        }
      } else {
        captchaQuestion.classList.remove('loading');
        captchaQuestion.textContent = 'Verification could not be loaded. Use the refresh control and try again.';
      }
    } catch (e) {
      console.log('CAPTCHA load failed:', e);
      captchaQuestion.classList.remove('loading');
      captchaQuestion.textContent = 'Verification could not be loaded. Use the refresh control and try again.';
    }
  }

  if (captchaRefreshBtn) {
    captchaRefreshBtn.addEventListener('click', function (e) {
      e.preventDefault();
      loadCaptcha();
    });
  }

  if (captchaOptions) {
    captchaOptions.addEventListener('keydown', function (e) {
      var buttons = Array.prototype.slice.call(captchaOptions.querySelectorAll('.captcha-option'));
      if (!buttons.length) return;
      var index = buttons.indexOf(document.activeElement);
      var next = -1;
      var rtl = captchaSection && captchaSection.getAttribute('dir') === 'rtl';
      var forward = e.key === 'ArrowDown' || (rtl ? e.key === 'ArrowLeft' : e.key === 'ArrowRight');
      var back = e.key === 'ArrowUp' || (rtl ? e.key === 'ArrowRight' : e.key === 'ArrowLeft');
      if (forward) {
        next = (index + 1 + buttons.length) % buttons.length;
      } else if (back) {
        next = (index - 1 + buttons.length) % buttons.length;
      }
      if (next < 0) return;
      e.preventDefault();
      buttons.forEach(function (button, buttonIndex) {
        button.tabIndex = buttonIndex === next ? 0 : -1;
      });
      buttons[next].focus();
    });
  }
  
  loadCaptcha();
  
  // OTP digit input handling
  otpDigits.forEach((digit, index) => {
    digit.addEventListener('input', function(e) {
      const value = e.target.value;
      
      // Only allow numbers
      if (!/^\d*$/.test(value)) {
        e.target.value = '';
        return;
      }
      
      // Move to next input
      if (value && index < otpDigits.length - 1) {
        otpDigits[index + 1].focus();
      }
      
      // Check if all digits are filled
      const code = getOTPCode();
      if (code.length === 6) {
        verifyOTP(code);
      }
    });
    
    digit.addEventListener('keydown', function(e) {
      // Handle backspace
      if (e.key === 'Backspace' && !e.target.value && index > 0) {
        otpDigits[index - 1].focus();
      }
    });
    
    // Handle paste
    digit.addEventListener('paste', function(e) {
      e.preventDefault();
      const pastedData = e.clipboardData.getData('text').replace(/\D/g, '').slice(0, 6);
      
      pastedData.split('').forEach((char, i) => {
        if (i < otpDigits.length) {
          otpDigits[i].value = char;
        }
      });
      
      if (pastedData.length === 6) {
        verifyOTP(pastedData);
      }
    });
  });
  
  function getOTPCode() {
    return Array.from(otpDigits).map(d => d.value).join('');
  }
  
  function clearOTPInputs() {
    otpDigits.forEach(d => d.value = '');
    otpDigits[0].focus();
  }
  
  // Resend OTP handling
  function startResendCountdown() {
    resendCountdown = 60;
    resendOtp.classList.add('disabled');
    
    resendInterval = setInterval(() => {
      resendCountdown--;
      resendTimer.textContent = resendCountdown;
      
      if (resendCountdown <= 0) {
        clearInterval(resendInterval);
        resendOtp.classList.remove('disabled');
        resendOtp.textContent = 'Resend code';
      }
    }, 1000);
  }
  
  resendOtp.addEventListener('click', async function(e) {
    e.preventDefault();
    if (resendOtp.classList.contains('disabled')) return;
    
    try {
      var response = await fetchWithRetry('/api/security/otp/resend', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          verification_id: verificationId.value
        })
      }, 15000, 1);
      var data = await response.json();
      
      if (data.success) {
        msg.textContent = 'New code sent!';
        msg.style.color = '#28a745';
        startResendCountdown();
        clearOTPInputs();
      } else {
        msg.textContent = data.message || 'Failed to resend code';
        msg.style.color = '#dc3545';
      }
    } catch (resendErr) {
      msg.textContent = 'Error sending code. Please try again.';
      msg.style.color = '#dc3545';
    }
  });
  
  // Switch to OTP step
  function showOTPStep(email, verId) {
    currentStep = 2;
    
    // Update UI
    step1.classList.remove('active');
    step1.classList.add('complete');
    step2.classList.add('active');
    
    credentialsSection.style.display = 'none';
    otpSection.classList.add('active');
    
    // Set values
    otpEmail.textContent = email;
    verificationId.value = verId;
    
    submitBtn.textContent = 'Verify & Sign In';
    
    // Start countdown
    startResendCountdown();
    
    // Focus first OTP input
    setTimeout(() => otpDigits[0].focus(), 100);
  }
  
  async function verifyOTP(code) {
    if (otpVerifyInFlight) return;
    otpVerifyInFlight = true;
    submitBtn.disabled = true;
    msg.textContent = 'Verifying...';
    msg.style.color = '#546e7a';
    
    try {
      var response = await fetchWithRetry('/api/security/otp/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          verification_id: verificationId.value,
          otp_code: code,
          trust_device: trustDevice.checked,
          device_fingerprint: getDeviceFingerprint()
        })
      }, 20000, 1);
      var data = await response.json();
      
      if (data.success) {
        msg.textContent = 'Verified! Completing login...';
        msg.style.color = '#28a745';
        completeLogin();
      } else {
        msg.textContent = data.message || 'Invalid code';
        msg.style.color = '#dc3545';
        clearOTPInputs();
        submitBtn.disabled = false;
        otpVerifyInFlight = false;
      }
    } catch (e) {
      msg.textContent = e.name === 'AbortError' ? 'Verification timed out. Please try again.' : 'Verification error. Please try again.';
      msg.style.color = '#dc3545';
      submitBtn.disabled = false;
      otpVerifyInFlight = false;
    }
  }
  
  async function completeLogin() {
    if (!pendingLoginData) {
      msg.textContent = 'Session expired. Please try again.';
      msg.style.color = '#dc3545';
      location.reload();
      return;
    }
    
    step2.classList.remove('active');
    step2.classList.add('complete');
    step3.classList.add('active');
    
    try {
      var otpLoginData = Object.assign({}, pendingLoginData);
      delete otpLoginData.captcha_token;
      var loginPayload = Object.assign(otpLoginData, {
        verified: true,
        verification_id: verificationId.value
      });

      var response = await fetchWithTimeout('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(loginPayload)
      }, 30000);
      var data = await response.json();
      
      if (data.token) {
        handleLoginSuccess(data, pendingLoginData.username);
      } else {
        msg.textContent = 'Login failed: ' + (data.error || 'Unknown error');
        msg.style.color = '#dc3545';
        submitBtn.disabled = false;
      }
    } catch (e) {
      msg.textContent = e.name === 'AbortError' ? 'The server is taking longer than usual. Please try again.' : 'Login error. Please try again.';
      msg.style.color = '#dc3545';
      submitBtn.disabled = false;
    }
  }
  
  var CUSTOMER_NEXT = {
    health_wallet: '/dashboard.html#health-wallet',
    investments: '/savings-portfolio.html',
    credit: '/dashboard.html#billing-settings',
    agent: '/dashboard.html#referrals',
    supplier: '/dashboard.html#referrals',
    claims: '/claims-chat.html?start=1'
  };

  function customerNextUrl() {
    var raw = '';
    try {
      raw = new URLSearchParams(window.location.search).get('next') || '';
    } catch (err) {
      raw = '';
    }
    var token = String(raw).toLowerCase().replace(/[^a-z_]/g, '');
    return CUSTOMER_NEXT[token] || '';
  }

  function loginInviteCode() {
    var raw = '';
    try {
      raw = new URLSearchParams(window.location.search).get('code') || '';
    } catch (err) {
      raw = '';
    }
    return String(raw).toUpperCase().replace(/[^A-Z0-9-]/g, '').slice(0, 80);
  }

  function customerDestination(url) {
    if (!url) return '';
    if (url.indexOf('/claims-chat.html') !== 0) return url;
    var code = loginInviteCode();
    if (!code) return url;
    return url + (url.indexOf('?') === -1 ? '?' : '&') + 'code=' + encodeURIComponent(code);
  }

  function getDashboardUrl(role) {
    // Keep every case aligned with ROLE_HOME in security/access_hierarchy.py.
    // Customer stays special: an allowlisted ?next= still wins.
    switch (role) {
      case 'admin': return '/admin.html';
      case 'media': return '/admin-media.html';
      case 'manager': return '/admin-ai-report.html';
      case 'development': return '/admin-desk.html';
      case 'agent': return '/agent-portal.html';
      case 'actuary': return '/actuary-dashboard.html';
      case 'supplier': return '/supplier-portal.html';
      case 'underwriter': return '/underwriter-dashboard.html';
      case 'claims':
      case 'claims_adjuster':
      case 'adjuster': return '/claims-adjuster-dashboard.html';
      case 'claims_agent':
      case 'claims_manager': return '/chat-process-review.html';
      case 'accountant': return '/accountant-dashboard.html';
      case 'compliance':
      case 'founder': return '/admin.html';
      case 'regulator': return '/regulator-dashboard.html';
      case 'customer': return customerDestination(customerNextUrl()) || '/dashboard.html';
      default: return '/login.html';
    }
  }

  // Handle successful login
  function handleLoginSuccess(data, username) {
    msg.textContent = 'Login successful! Redirecting...';
    msg.style.color = '#28a745';
    submitBtn.disabled = true;

    const targetUrl = getDashboardUrl(String(data.role || '').toLowerCase());

    try {
      safeStorageSet(localStorage, 'phins_token', data.token);
      safeStorageSet(sessionStorage, 'phins_token', data.token);
      safeStorageSet(sessionStorage, 'username', username);

      const sessionObj = {
        customer_id: data.customer_id || null,
        username: username,
        role: data.role || 'customer',
        name: data.name || username,
        token: data.token,
        login_time: new Date().toISOString()
      };
      safeStorageSet(localStorage, 'session', JSON.stringify(sessionObj));
      safeStorageSet(sessionStorage, 'user_role', data.role || 'customer');

      if (data.customer_id) {
        safeStorageSet(localStorage, 'customer_id', data.customer_id);
        safeStorageSet(sessionStorage, 'customer_id', data.customer_id);
        safeStorageSet(localStorage, 'phins_customer_id', data.customer_id);
      } else if (data.role === 'customer') {
        console.warn('Customer login successful but no customer_id in response:', data);
      }

      safeStorageSet(localStorage, 'phins_device_fp', getDeviceFingerprint());
    } catch (storageErr) {
      console.warn('Non-critical: failed to persist session data', storageErr);
    }

    console.log('Session stored:', { username, role: data.role });

    setTimeout(() => { window.location.href = targetUrl; }, 400);

    setTimeout(() => {
      if (submitBtn.disabled) {
        submitBtn.disabled = false;
        msg.textContent = 'Redirect may have been blocked. Click here to continue.';
        msg.style.color = '#1565c0';
        msg.style.cursor = 'pointer';
        msg.onclick = () => { window.location.href = targetUrl; };
      }
    }, 5000);
  }
  
  // Main form submission
  form.addEventListener('submit', async function (e) {
    e.preventDefault();
    
    if (currentStep === 2) {
      var code = getOTPCode();
      if (code.length === 6) {
        verifyOTP(code);
      } else {
        msg.textContent = 'Please enter the 6-digit code';
        msg.style.color = '#dc3545';
      }
      return;
    }
    
    var username = form.username.value.trim();
    var password = form.password.value;
    var captchaValue = captchaAnswer.value.trim();
    var captchaIdValue = captchaId.value;
    
    if (!username || !password) {
      msg.textContent = 'Please enter username and password';
      msg.style.color = '#dc3545';
      return;
    }
    
    if (captchaSection.style.display !== 'none') {
      if (!captchaValue) {
        msg.textContent = 'Please complete the verification';
        msg.style.color = '#dc3545';
        var firstOption = captchaOptions && captchaOptions.querySelector('.captcha-option');
        if (firstOption && captchaSection.classList.contains('is-choice')) firstOption.focus();
        else captchaAnswer.focus();
        return;
      }
    }
    
    msg.textContent = 'Signing in...';
    msg.style.color = '#546e7a';
    submitBtn.disabled = true;
    
    try {
      // The login request carries the signed question and the typed answer.
      // A separate verify call is not required, so a correct password is not
      // rejected just because another server handled the first request, and
      // a failure does not replace the question.
      var loginData = {
        username: username,
        password: password,
        device_fingerprint: getDeviceFingerprint(),
        user_agent: navigator.userAgent,
        captcha_token: captchaIdValue,
        captcha_challenge: captchaIdValue,
        captcha_response: captchaValue
      };
      
      var response = await fetchWithTimeout('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(loginData)
      }, 30000);
      var data = await response.json();
      
      if (data.requires_otp) {
        pendingLoginData = loginData;
        showOTPStep(data.masked_email || '***@***.com', data.verification_id);
        msg.textContent = 'Please enter the verification code sent to your email';
        msg.style.color = '#e65100';
        submitBtn.disabled = false;
        
      } else if (data.token) {
        handleLoginSuccess(data, username);
        
      } else {
        msg.textContent = 'Login failed: ' + (data.error || 'Invalid credentials');
        msg.style.color = '#dc3545';
        submitBtn.disabled = false;
        var errText = String(data.error || '');
        if (/expired/i.test(errText)) {
          loadCaptcha();
        } else if (/not accepted/i.test(errText)) {
          captchaAnswer.value = '';
          if (captchaOptions) {
            var chosen = captchaOptions.querySelectorAll('.captcha-option');
            for (var optionIndex = 0; optionIndex < chosen.length; optionIndex++) {
              chosen[optionIndex].classList.remove('selected');
              chosen[optionIndex].setAttribute('aria-checked', 'false');
            }
          }
          captchaSection.classList.remove('captcha-shake');
          void captchaSection.offsetWidth;
          captchaSection.classList.add('captcha-shake');
          var retryOption = captchaOptions && captchaOptions.querySelector('.captcha-option');
          if (retryOption && captchaSection.classList.contains('is-choice')) retryOption.focus();
          else captchaAnswer.focus();
        }
      }
      
    } catch (err) {
      console.error('Login error:', err);
      if (err.name === 'AbortError') {
        msg.textContent = 'The server is taking longer than usual. Please try again.';
      } else if (!navigator.onLine) {
        msg.textContent = 'You appear to be offline. Please check your connection.';
      } else {
        msg.textContent = 'Connection error. Please try again.';
      }
      msg.style.color = '#dc3545';
      submitBtn.disabled = false;
    }
  });
});
