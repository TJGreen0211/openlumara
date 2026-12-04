const AudioManager = {
    db: null,
    audioContext: null,
    masterGainNode: null, // Reusable gain node for performance
    buffers: {
        send_message: null,
        response_start: null,
        processing: null,
        typewriter: null,
        typing: null,
        token: null,
        completion: null,
        reasoning_end: null
    },
    volume: 1.0, // Default volume (0.0 to 1.0)
    tokenVolume: 0.7,
    isReasoningPlaying: false, // Track reasoning chime state
    processingSound: null, // Track processing sound state
    processingStartTime: 0, // Track when processing started
    toneTimer: null, // Timer for processing tones

    SOUND_DEFAULTS: {
        send_message: true,
        response_start: true,
        processing: false,
        token: false,
        typing: true,
        reasoning_end: false,
        completion: true,
        typewriter: false
    },

    // Initialize IndexedDB and AudioContext
    init: function() {
        return new Promise((resolve, reject) => {
            // Load volume from storage
            this.volume = parseFloat(localStorage.getItem('sfxVolume') || '1.0');

            // 1. Open IndexedDB
            const request = indexedDB.open('TypewriterSoundsDB', 1);

            request.onerror = (event) => {
                console.error('IndexedDB error:', event.target.error);
                reject(event.target.error);
            };

            request.onsuccess = async (event) => {
                this.db = event.target.result;

                // 2. Pre-load sounds from DB into memory
                await this.loadSoundsFromDB();
                resolve();
            };

            request.onupgradeneeded = (event) => {
                const db = event.target.result;
                if (!db.objectStoreNames.contains('sounds')) {
                    db.createObjectStore('sounds', { keyPath: 'id' });
                }
            };
        });
    },

    // Load buffers from IndexedDB into memory
    loadSoundsFromDB: async function() {
        if (!this.db) return;

        const load = (id) => {
            return new Promise((resolve) => {
                const transaction = this.db.transaction(['sounds'], 'readonly');
                const store = transaction.objectStore('sounds');
                const request = store.get(id);

                request.onsuccess = async (event) => {
                    if (event.target.result && event.target.result.data) {
                        const arrayBuffer = event.target.result.data;
                        try {
                            const buffer = await this.decode(arrayBuffer);
                            this.buffers[id] = buffer;
                        } catch (e) {
                            console.warn(`Failed to decode audio buffer for ${id}:`, e);
                        }
                    }
                    resolve();
                };
                request.onerror = () => resolve();
            });
        };

        await Promise.all([
            load('send_message'), load('response_start'), load('typewriter'),
            load('typing'), load('token'), load('completion'), load('reasoning_end'),
            load('processing')
        ]);
    },

    getAudioContext: function() {
        if (!this.audioContext) {
            this.audioContext = new (window.AudioContext || window.webkitAudioContext)();

            // Create a single master gain node once to avoid creating
            // new nodes for every sound play event
            this.masterGainNode = this.audioContext.createGain();
            this.masterGainNode.gain.value = this.volume;
            this.masterGainNode.connect(this.audioContext.destination);
        }
        return this.audioContext;
    },

    // decodes sound files without the playback context: creating that one at page
    // load (to decode stored custom sounds) can start audio output by itself where
    // autoplay is allowed (e.g. an installed Android app), pausing other apps' music.
    // an AudioBuffer plays in any context; a rate mismatch is resampled on playback
    _decoder: null,
    decode: function(arrayBuffer) {
        if (!this._decoder) {
            const Offline = window.OfflineAudioContext || window.webkitOfflineAudioContext;
            if (!Offline) {
                return this.getAudioContext().decodeAudioData(arrayBuffer);
            }
            this._decoder = new Offline(1, 1, 48000);
        }
        // old Safari's decodeAudioData is callback-only and returns undefined
        return new Promise((resolve, reject) => {
            const p = this._decoder.decodeAudioData(arrayBuffer, resolve, reject);
            if (p && p.then) p.then(resolve, reject);
        });
    },

    // Master mute: sounds are muted unless the user explicitly unmutes them
    isMuted: function() {
        try {
            return localStorage.getItem('sfxMuted') !== 'false';
        } catch (e) {
            return true;
        }
    },

    setMuted: function(muted) {
        try {
            localStorage.setItem('sfxMuted', String(muted));
        } catch (e) {}
        if (muted) {
            this.stopProcessingSound();
        } else {
            // the unmute tap is a user gesture, and the page-wide listener ran before
            // the flag flipped (so it skipped): start the output now, or the first
            // chime that arrives without a tap (reply start/completion) stays silent on iOS
            this.resumeContext();
        }
    },

    // Set volume (0.0 to 1.0)
    setVolume: function(vol) {
        this.volume = vol;
        localStorage.setItem('sfxVolume', vol);

        // Update the master gain node immediately if it exists
        if (this.masterGainNode) {
            this.masterGainNode.gain.value = vol;
        }
    },
    // only the token sound uses this (it scales its own envelope by it, see play());
    // the master gain stays at the main volume
    setTokenVolume: function(vol) {
        this.tokenVolume = vol;
        localStorage.setItem('sfxTokenVolume', vol);
    },
    setTokenFreq: function(freq) {
        this.tokenFreq = freq;
        localStorage.setItem('sfxTokenFreq', freq);
    },

    // Save a file to IndexedDB
    saveFile: async function(id, file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = async (e) => {
                try {
                    const arrayBuffer = e.target.result;

                    // Wait for the indexeddb save to actually complete
                    const putPromise = new Promise((innerResolve, innerReject) => {
                        const tx = this.db.transaction(['sounds'], 'readwrite');
                        const store = tx.objectStore('sounds');
                        const req = store.put({ id, data: arrayBuffer });
                        req.onsuccess = () => innerResolve();
                        req.onerror = () => innerReject(req.error);
                    });
                    await putPromise;

                    // decodeAudioData returns a Promise, must be awaited
                    this.buffers[id] = await this.decode(arrayBuffer);
                    resolve(true);
                } catch (err) {
                    console.error('Error saving audio file:', err);
                    reject(err);
                }
            };
            reader.readAsArrayBuffer(file);
        });
    },


    // Delete a file from IndexedDB
    deleteFile: function(id) {
        this.buffers[id] = null;
        if (this.db) {
            const transaction = this.db.transaction(['sounds'], 'readwrite');
            const store = transaction.objectStore('sounds');
            store.delete(id);
        }
    },

    // Load and cache audio from a Data URL (base64)
    loadFromDataURL: function(id, dataUrl) {
        return new Promise(async (resolve, reject) => {
            try {
                // Strip data URI prefix if present (e.g., "data:audio/mp3;base64,")
                const base64 = dataUrl.includes(',') ? dataUrl.split(',')[1] : dataUrl;
                const byteString = atob(base64);
                const ab = new ArrayBuffer(byteString.length);
                const ia = new Uint8Array(ab);
                for (let i = 0; i < byteString.length; i++) {
                    ia[i] = byteString.charCodeAt(i);
                }
                const buffer = await this.decode(ab);
                this.buffers[id] = buffer;
                resolve(true);
            } catch (err) {
                console.error('Error decoding audio data URL:', err);
                reject(err);
            }
        });
    },

    // Resume the AudioContext immediately (fixes mobile autoplay policies).
    // never while muted: a running context claims the phone's audio output, which
    // can pause music playing in other apps, for sounds that will never play
    resumeContext: function() {
        if (this.isMuted()) return;
        const ctx = this.getAudioContext();
        if (ctx && ctx.state === 'suspended') {
            ctx.resume().catch(() => {});
        }
    },

    // Play the sound asynchronously to avoid UI blocking
    play: function(id) {
        if (this.isMuted()) return;

        // ── Check Storage or Fallback to Built-in Defaults ──
        let isEnabled = true;
        try {
            if (typeof localStorage !== 'undefined') {
                const stored = localStorage.getItem(`${id}SoundEnabled`);
                if (stored !== null) {
                    isEnabled = stored === 'true';
                } else {
                    // If storage is empty/failed, use the built-in default
                    isEnabled = this.SOUND_DEFAULTS[id] !== false;
                }
            }
        } catch (e) {
            isEnabled = this.SOUND_DEFAULTS[id] !== false;
        }

        if (!isEnabled) return;

        // ── Critical: Resume context synchronously on user gesture ──
        this.resumeContext();

        // ── Typing suppression during reasoning chime ──
        if ((id === 'typing' || id === 'typewriter') && this.isReasoningPlaying) {
            return; // Skip typing sound while reasoning chime is active
        }

        const buffer = this.buffers[id];
        const typingFreq = Number(localStorage.getItem('typingFreq')) || 440;

        if (!buffer) {
            const ctx = this.getAudioContext();

            const configs = {
                send_message:    { freq: 220,  dur: 0.25 },
                response_start:  { freq: 220,  dur: 0.25 },
                reasoning_end:   { freq: 220,  dur: 0.25 },
                completion:      { freq: 440,  dur: 0.25 }
            };

            const cfg = configs[id] || { freq: 440, dur: 0.2 };
            const t = ctx.currentTime;
            const vol = this.volume;
            const master = this.masterGainNode;

            // ── Warmer: Lower cutoff + smoother roll-off ──
            const lpf = ctx.createBiquadFilter();
            lpf.type = 'lowpass';
            lpf.frequency.value = 1800; // Reduced from 2kHz for more warmth
            lpf.Q.value = 0.8; // Gentler slope, less harsh transition

            // a stopped oscillator stays wired into the graph (keeping its gain, panner and
            // the filter alive) until it's disconnected: once every source of this sound has
            // ended, unplug all of its nodes. the shared master gain is never in this list
            const soundNodes = [lpf];
            let liveSources = 0;
            const track = (src, ...nodes) => {
                liveSources++;
                soundNodes.push(src, ...nodes);
                src.onended = () => {
                    if (--liveSources > 0) return;
                    soundNodes.forEach(n => { try { n.disconnect(); } catch (e) { /* already gone */ } });
                };
            };

            // ── Helper: Schedule a single sine tone with smoother attack ──
            const playTone = (freq, startTime, attack = 0, decay = 0.01, volScale = 0.8) => {
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();

                osc.type = 'sine';
                osc.frequency.value = freq;

                osc.connect(gain);
                gain.connect(lpf);
                lpf.connect(master);

                // 3ms attack for a rounder, less clicky onset
                gain.gain.setValueAtTime(0, startTime);
                gain.gain.linearRampToValueAtTime(vol * volScale, startTime + 0.003);
                gain.gain.exponentialRampToValueAtTime(0.001, startTime + 0.003 + decay);

                track(osc, gain);
                osc.start(startTime);
                osc.stop(startTime + 0.003 + decay + 0.05);
            };

            // ── Helper: Schedule a panned harmonic tone ──
            const playHarmonic = (freqMultiplier, delay, volScale = 0.7, pan = -0.2) => {
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();
                const panner = ctx.createStereoPanner();

                osc.type = 'sine';
                osc.frequency.value = cfg.freq * freqMultiplier;
                panner.pan.value = pan;

                osc.connect(gain);
                gain.connect(panner);
                panner.connect(lpf);
                lpf.connect(master);

                const t2 = t + delay;
                gain.gain.setValueAtTime(0, t2);
                gain.gain.linearRampToValueAtTime(vol * volScale, t2 + 0.003); // 3ms attack
                gain.gain.exponentialRampToValueAtTime(0.001, t2 + 0.003 + 0.25);

                track(osc, gain, panner);
                osc.start(t2);
                osc.stop(t2 + 0.3);
            };

            if (id === 'token') {
                const tokenFreq = Number(localStorage.getItem('sfxTokenFreq')) || 400;
                // independent volume setting (0 is a valid value: silent)
                const storedTokenVol = parseFloat(localStorage.getItem('sfxTokenVolume'));
                const tokenVol = Number.isFinite(storedTokenVol) ? storedTokenVol : 0.7;
                // an exponential ramp can't reach 0, so a muted token sound just isn't played
                if (tokenVol <= 0) return;
                ctx.resume();

                const osc1 = ctx.createOscillator();
                const osc2 = ctx.createOscillator();
                const gain = ctx.createGain();

                osc1.type = 'triangle';
                osc2.type = 'triangle';
                osc1.frequency.value = tokenFreq * 0.83; // ~7500hz base
                osc2.frequency.value = (tokenFreq * 0.83) * 1.02; // slightly detuned chime

                // smooth exponential envelope with safe UI volume scaled by tokenVolume
                const peakVol = 0.025 * tokenVol;
                gain.gain.setValueAtTime(0, t);
                gain.gain.exponentialRampToValueAtTime(0.0005, t + 0.003);
                gain.gain.exponentialRampToValueAtTime(peakVol, t + 0.005);   // peak volume scaled by independent setting
                gain.gain.exponentialRampToValueAtTime(0.0005, t + 0.080);  // smooth fade out


                osc1.connect(gain);
                osc2.connect(gain);
                gain.connect(master);

                track(osc1, gain);
                track(osc2);
                osc1.start(t);
                osc2.start(t);
                osc1.stop(t + 0.085);
                osc2.stop(t + 0.085);
                return;
            }


            if (id === 'typing') {
                const freq = typingFreq;

                const osc = ctx.createOscillator();
                osc.type = 'sine';
                osc.frequency.value = freq;

                const gain = ctx.createGain();
                gain.gain.value = 0;

                // Chain: osc → LPF → gain → master
                osc.connect(lpf);
                lpf.connect(gain);
                gain.connect(master);

                track(osc, gain);
                osc.start(t);

                // Envelope: 10ms attack, 100ms decay
                // Adjusted volume to match token sound (~25%)
                gain.gain.linearRampToValueAtTime(vol * 0.7, t + 0.01);
                gain.gain.exponentialRampToValueAtTime(0.00001, t + 0.1);
                osc.stop(t + 0.1);

                return;
            }

            if (id === 'send_message') {
                // First note (warm base, smooth attack)
                playTone(440, t, 0.008, 0.20, 0.7);

                // Second note (slightly higher, softer, clear spacing)
                playTone(330, t + 0.08, 0.008, 0.20, 0.6);

                return; // ⚠️ CRITICAL
            }

            if (id === 'response_start') {
                // inverse of send_message

                // Second note (slightly higher, softer, clear spacing)
                playTone(330, t, 0.008, 0.20, 0.7);

                // First note (warm base, smooth attack)
                playTone(440, t + 0.08, 0.008, 0.20, 0.6);
                return; // ⚠️ CRITICAL
            }

            if (id === 'reasoning_end') {
                // Warm base tone (smoother attack, resolving decay)
                this.isReasoningPlaying = true;

                // Soft fifth harmonic (wider spacing)
                playHarmonic(1.5, 0.10, 0.7, -0.3);

                // Gentle octave harmonic (clear resolution)
                playHarmonic(2.0, 0.20, 0.6, 0.3);

                setTimeout(() => {
                    this.isReasoningPlaying = false;
                }, 250);
            }

            // === GENERIC FALLBACK (other sounds) ===
            playTone(cfg.freq, t, 0, cfg.dur, 0.8);

            if (id === 'completion') {
                // First harmonic (softer, lower interval)
                playHarmonic(1.5, 0.10, 0.7, -0.3);

                // Second harmonic (gentle resolution)
                playHarmonic(2.0, 0.22, 0.6, 0.3);
            }

        }

        // Use setTimeout(..., 0) to push execution to the next event loop tick.
        // This ensures the audio logic does not block the typewriter animation frame.
        // Note: ctx.resume() is handled synchronously at the top of this function
        // and via global click listeners to comply with mobile browser autoplay policies.
        setTimeout(() => {
            try {
                const ctx = this.getAudioContext();
                const source = ctx.createBufferSource();
                source.buffer = buffer;

                // Connect source directly to the cached master gain node.
                // This avoids creating a new GainNode on every keystroke.
                source.connect(this.masterGainNode);
                source.onended = () => source.disconnect();

                source.start(0);
            } catch (e) {
                console.warn('Error playing sound:', e);
            }
        }, 0);
    },

    playProcessingSound: function() {
        if (this.isMuted() || localStorage.getItem(`processingSoundEnabled`) !== 'true') {
            return;
        }

        // Stop any sound currently playing immediately
        if (this.processingSound) this.stopProcessingSound();

        // Synchronously resume context for mobile compatibility
        this.resumeContext();

        if (this.buffers['processing']) {
            // --- PLAY SOUND FILE ---
            const ctx = this.getAudioContext();
            const source = ctx.createBufferSource();
            source.buffer = this.buffers['processing']; // Use your loaded file
            source.connect(this.masterGainNode);
            source.onended = () => source.disconnect();
            source.start();

            this.processingSound = {
                stop: () => {
                    try { source.stop(); } catch(e) {} // Stop immediately
                    this.processingSound = null;
                }
            };
        } else {
            // --- FALLBACK TO SYNTH (Optional) ---
            // Plays soft, intermittent waiting tones
            const ctx = this.getAudioContext();
            const convolver = ctx.createConvolver();
            const masterFilter = ctx.createBiquadFilter();

            // Create atmospheric reverb
            const rate = ctx.sampleRate;
            const length = rate * 1.2;
            const impulse = ctx.createBuffer(2, length, rate);
            const dataL = impulse.getChannelData(0);
            const dataR = impulse.getChannelData(1);
            for (let i = 0; i < length; i++) {
                const decay = Math.pow(1 - i / length, 2.5) * Math.sin((i / length) * Math.PI);
                dataL[i] = (Math.random() * 2 - 1) * decay;
                dataR[i] = (Math.random() * 2 - 1) * decay;
            }
            convolver.buffer = impulse;

            // Filter to soften the tones
            masterFilter.type = 'lowpass';
            masterFilter.frequency.value = 1200;
            masterFilter.Q.value = 0.5;
            // wired once here, not on every tone: each tone used to re-connect the same pair
            masterFilter.connect(convolver);
            convolver.connect(this.masterGainNode);

            // Single frequency
            const baseFrequency = 196.00;

            // --- TRACK START TIME ---
            this.processingStartTime = ctx.currentTime;
            let isPlaying = true;

            const playSoftTone = () => {
                if (!isPlaying) return;

                // Check if total processing time is less than 0.5s
                const elapsed = ctx.currentTime - this.processingStartTime;
                if (elapsed < 0.5) {
                    // Wait and check again (prevents playing sound for very short requests)
                    this.toneTimer = setTimeout(playSoftTone, 100);
                    return;
                }

                // --- PLAY THE TONE ---
                const osc = ctx.createOscillator();
                const gain = ctx.createGain();

                osc.type = 'sine';
                osc.frequency.value = baseFrequency;

                // Soft attack and release (shorter than delay for clean separation)
                const now = ctx.currentTime;
                gain.gain.setValueAtTime(0, now);
                gain.gain.linearRampToValueAtTime(0.12, now + 0.05);
                gain.gain.exponentialRampToValueAtTime(0.001, now + 1.5);

                osc.connect(gain);
                gain.connect(masterFilter);
                osc.onended = () => { osc.disconnect(); gain.disconnect(); };

                osc.start(now);
                osc.stop(now + 1.5);

                // Fixed 2 second delay for the next tone
                const delay = 2000;
                this.toneTimer = setTimeout(playSoftTone, delay);
            };

            // Start the first tone (it will internally wait if < 0.2s elapsed)
            playSoftTone();

            // Cleanup function
            this.processingSound = {
                stop: () => {
                    isPlaying = false;
                    if (this.toneTimer) clearTimeout(this.toneTimer);
                    this.processingSound = null;
                    // let the last tone (1.5s) and its reverb tail (1.2s) ring out, then drop
                    // the filter and reverb: each processing session built its own pair
                    setTimeout(() => {
                        try { masterFilter.disconnect(); convolver.disconnect(); } catch (e) { /* gone */ }
                    }, 3000);
                }
            };
        }
    },

    stopProcessingSound: function() {
        if (this.processingSound) {
            this.processingSound.stop();
        }
    },
};

// Initialize on load
document.addEventListener('DOMContentLoaded', () => {
    AudioManager.init().catch(e => console.warn('AudioManager failed to init', e));
});

// Global listeners to resume AudioContext on any user interaction (fixes mobile autoplay policies)
// Attaching to window ensures they work even if user interacts before DOMContentLoaded
(function attachGlobalListeners() {
    // AudioManager is a top-level const, which is not a window property
    const resumeAudio = () => {
        if (typeof AudioManager !== 'undefined') {
            AudioManager.resumeContext();
        }
    };
    document.addEventListener('click', resumeAudio, true);
    document.addEventListener('touchstart', resumeAudio, true);
})();
