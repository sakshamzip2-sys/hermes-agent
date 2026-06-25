---
name: voice-mode
description: Set up and configure voice interaction with Hermes Agent across platforms (CLI, web, mobile)
tags: [hermes, voice, audio, speech-to-text, text-to-speech, stt, tts]
version: 1.0.0
---

# Voice Mode Setup

Configure voice interaction with Hermes Agent for hands-free operation.

## When to Use This Skill

- Setting up voice input/output with Hermes
- Configuring speech-to-text (STT) services
- Configuring text-to-speech (TTS) services
- Enabling voice in CLI, web, or mobile interfaces
- Troubleshooting voice recognition or audio issues
- Optimizing voice interaction performance

## Overview

Hermes supports voice interaction through:
- **Speech-to-Text (STT)**: Convert spoken input to text
- **Text-to-Speech (TTS)**: Convert Hermes responses to speech
- **Voice Activity Detection (VAD)**: Detect when user is speaking
- **Multiple Platforms**: CLI, web interface, mobile apps

## Prerequisites

- Hermes Agent installed and configured
- Audio input device (microphone)
- Audio output device (speakers/headphones)
- Internet connection (for cloud STT/TTS providers)
- Or local models for offline operation

## Voice Provider Options

### Cloud Providers (Recommended for Quality)

**OpenAI Whisper API** (STT):
- High accuracy, multilingual
- Requires API key
- Network latency ~500ms-2s

**OpenAI TTS** (TTS):
- Natural voices (alloy, echo, fable, onyx, nova, shimmer)
- Requires API key
- Fast synthesis

**Google Cloud Speech** (STT):
- Excellent accuracy
- Requires GCP account
- Good for real-time streaming

**Google Cloud Text-to-Speech** (TTS):
- WaveNet voices (highest quality)
- Requires GCP account
- Multiple voices and languages

**Azure Speech Services** (STT + TTS):
- Good accuracy and quality
- Requires Azure account
- Neural voices available

### Local/Offline Providers

**Whisper (local)** (STT):
- Run OpenAI Whisper models locally
- No API key needed
- Requires GPU for real-time (or faster CPU)
- Models: tiny, base, small, medium, large

**Coqui TTS** (TTS):
- Open-source TTS
- Multiple voice models
- CPU or GPU inference
- No API key needed

**Piper** (TTS):
- Fast, lightweight TTS
- Good quality voices
- CPU-friendly
- No dependencies on cloud services

## Quick Start: CLI Voice Mode

### 1. Install Audio Dependencies

```bash
# Ubuntu/Debian
sudo apt update
sudo apt install -y portaudio19-dev python3-pyaudio ffmpeg

# macOS
brew install portaudio ffmpeg

# Fedora/RHEL
sudo dnf install -y portaudio-devel ffmpeg
```

### 2. Configure Voice Provider

#### Option A: OpenAI (Cloud)

```bash
# Set API key
export OPENAI_API_KEY="sk-..."

# Configure Hermes
hermes config set voice.stt.provider openai
hermes config set voice.stt.model whisper-1

hermes config set voice.tts.provider openai
hermes config set voice.tts.model tts-1
hermes config set voice.tts.voice alloy  # or echo, fable, onyx, nova, shimmer
```

#### Option B: Local Whisper (Offline)

```bash
# Install whisper
pip install openai-whisper

# Or use faster-whisper
pip install faster-whisper

# Configure Hermes
hermes config set voice.stt.provider whisper-local
hermes config set voice.stt.model base  # or tiny, small, medium, large
hermes config set voice.stt.device cuda  # or cpu

# TTS with Piper (local)
pip install piper-tts

hermes config set voice.tts.provider piper
hermes config set voice.tts.model en_US-lessac-medium
```

### 3. Enable Voice Mode

```bash
# Enable voice
hermes config set voice.enabled true

# Configure audio devices (optional, auto-detected by default)
hermes config set voice.input_device 0  # Use default
hermes config set voice.output_device 0

# Set activation method
hermes config set voice.activation push_to_talk  # or 'voice_activity', 'wake_word'
```

### 4. Start Voice Interaction

```bash
# Start Hermes in voice mode
hermes voice

# Or start regular CLI with voice enabled
hermes chat --voice
```

### 5. Interact

**Push-to-Talk Mode**:
- Press and hold Space or configured key
- Speak your request
- Release when done
- Hermes processes and responds with voice

**Voice Activity Detection**:
- Just start speaking
- Pause for silence detection
- Hermes responds automatically

**Wake Word**:
- Say wake word ("Hey Hermes" by default)
- Speak your request
- Hermes responds

## Detailed Configuration

### Speech-to-Text (STT) Settings

```bash
# Provider selection
hermes config set voice.stt.provider openai  # or whisper-local, google, azure

# Model selection (provider-specific)
hermes config set voice.stt.model whisper-1  # OpenAI
hermes config set voice.stt.model base       # Local Whisper

# Language (auto-detect or specify)
hermes config set voice.stt.language auto    # or 'en', 'es', 'fr', etc.

# Audio quality
hermes config set voice.stt.sample_rate 16000  # Hz
hermes config set voice.stt.channels 1         # Mono

# Processing
hermes config set voice.stt.timeout 30         # Seconds
hermes config set voice.stt.phrase_timeout 3   # Seconds of silence to end
```

### Text-to-Speech (TTS) Settings

```bash
# Provider selection
hermes config set voice.tts.provider openai  # or piper, coqui, google, azure

# Voice selection (provider-specific)
hermes config set voice.tts.voice alloy      # OpenAI: alloy, echo, fable, onyx, nova, shimmer
hermes config set voice.tts.voice en_US-lessac-medium  # Piper

# Speed and quality
hermes config set voice.tts.speed 1.0        # 0.5-2.0 (1.0 = normal)
hermes config set voice.tts.quality high     # or 'medium', 'low'

# Audio format
hermes config set voice.tts.format mp3       # or 'wav', 'opus'
hermes config set voice.tts.sample_rate 24000
```

### Voice Activity Detection (VAD)

```bash
# Enable VAD
hermes config set voice.vad.enabled true

# Sensitivity (0.0-1.0, higher = more sensitive)
hermes config set voice.vad.sensitivity 0.5

# Energy threshold (auto or specific value)
hermes config set voice.vad.energy_threshold auto

# Silence detection
hermes config set voice.vad.silence_duration 1.5  # Seconds to consider speech ended

# Noise reduction
hermes config set voice.vad.noise_reduction true
```

### Wake Word Configuration

```bash
# Enable wake word
hermes config set voice.activation wake_word

# Set wake word
hermes config set voice.wake_word "hey hermes"  # or custom phrase

# Wake word sensitivity
hermes config set voice.wake_word.sensitivity 0.5  # 0.0-1.0

# Confirmation sound
hermes config set voice.wake_word.confirmation_sound true
```

### Audio Device Selection

```bash
# List available devices
hermes voice devices

# Set specific devices
hermes config set voice.input_device 0   # Microphone device index
hermes config set voice.output_device 1  # Speaker device index

# Or by name
hermes config set voice.input_device "USB Microphone"
hermes config set voice.output_device "Built-in Speakers"
```

## Platform-Specific Setup

### CLI Voice Mode

Standard setup as described in Quick Start section.

Additional CLI options:
```bash
# Start with specific profile
hermes voice --profile work

# Use specific voice settings
hermes voice --stt openai --tts openai --voice nova

# Debug mode
hermes voice --debug

# Record session
hermes voice --record ~/voice-sessions/
```

### Web Interface Voice

Enable voice in web interface:

```bash
# Enable web gateway
hermes config set gateway.web.enabled true
hermes config set gateway.web.port 8080

# Enable voice in web
hermes config set gateway.web.voice.enabled true
hermes config set gateway.web.voice.stt openai
hermes config set gateway.web.voice.tts openai

# Start web gateway
hermes gateway start web

# Access at http://localhost:8080
# Click microphone button to use voice
```

Web interface uses browser's Web Speech API by default for STT, falls back to configured provider.

### Mobile App Voice

Voice enabled by default in mobile apps.

Configure server-side processing:
```bash
# Mobile app sends audio to Hermes server
hermes config set gateway.mobile.voice.enabled true
hermes config set gateway.mobile.voice.stt openai
hermes config set gateway.mobile.voice.tts openai

# Start mobile gateway
hermes gateway start mobile
```

In mobile app settings:
- Enable "Voice Mode"
- Choose activation method (tap-to-talk, voice activity, wake word)
- Select voice preference
- Adjust speech speed

### Telegram Voice Messages

Process voice messages in Telegram bot:

```bash
# Enable voice message processing
hermes config set gateway.telegram.voice.enabled true
hermes config set gateway.telegram.voice.stt openai

# Users can send voice messages to bot
# Bot transcribes, processes, and responds with text or voice
```

### Discord Voice Channels

Join Discord voice channels:

```bash
# Enable voice channel support
hermes config set gateway.discord.voice.enabled true
hermes config set gateway.discord.voice.channel_id 1234567890

# Bot joins voice channel and listens
# Responds with synthesized voice
hermes gateway start discord
```

## Advanced Features

### Multilingual Voice

Support multiple languages:

```bash
# Auto-detect language
hermes config set voice.stt.language auto

# Or set specific language
hermes config set voice.stt.language es  # Spanish

# Multi-language support
hermes config set voice.languages "en,es,fr,de"

# Auto-switch TTS voice based on detected language
hermes config set voice.tts.auto_language true
```

### Voice Profiles

Create different voice profiles for different contexts:

```bash
# Create professional profile
hermes config set voice.profiles.professional.tts.voice onyx
hermes config set voice.profiles.professional.tts.speed 0.95
hermes config set voice.profiles.professional.formality high

# Create casual profile
hermes config set voice.profiles.casual.tts.voice nova
hermes config set voice.profiles.casual.tts.speed 1.1
hermes config set voice.profiles.casual.formality low

# Switch profiles
hermes voice --profile professional
```

### Voice Commands

Enable voice command shortcuts:

```bash
# Enable voice commands
hermes config set voice.commands.enabled true

# Configure commands
hermes config set voice.commands.stop "stop,cancel,nevermind"
hermes config set voice.commands.repeat "repeat,say again"
hermes config set voice.commands.faster "faster,speed up"
hermes config set voice.commands.slower "slower,slow down"
```

### Voice Interruption

Allow interrupting Hermes while speaking:

```bash
# Enable interruption
hermes config set voice.interruption.enabled true

# Interruption detection sensitivity
hermes config set voice.interruption.sensitivity 0.7
```

### Voice Buffering and Streaming

Optimize for real-time or quality:

```bash
# Streaming mode (lower latency)
hermes config set voice.mode streaming

# Buffer size for streaming STT
hermes config set voice.stt.buffer_size 4096

# TTS streaming (speak as text is generated)
hermes config set voice.tts.streaming true
```

### Local Model Optimization

Optimize local Whisper/TTS models:

```bash
# Use faster-whisper for speed
pip install faster-whisper

hermes config set voice.stt.provider faster-whisper
hermes config set voice.stt.model base
hermes config set voice.stt.device cuda  # or cpu
hermes config set voice.stt.compute_type float16  # or int8 for speed

# Quantization for faster inference
hermes config set voice.stt.quantization int8

# Batch processing
hermes config set voice.stt.batch_size 8
```

### Voice Session Recording

Record voice sessions for review:

```bash
# Enable recording
hermes config set voice.recording.enabled true
hermes config set voice.recording.path ~/voice-recordings/

# Record audio, transcript, or both
hermes config set voice.recording.format both  # or 'audio', 'transcript'

# Auto-transcription of recordings
hermes config set voice.recording.auto_transcribe true
```

## Performance Tuning

### Reduce Latency

```bash
# Use streaming STT
hermes config set voice.stt.streaming true

# Reduce buffer size
hermes config set voice.stt.buffer_size 2048

# Use faster local model
hermes config set voice.stt.model tiny  # Fastest, lower accuracy

# Enable TTS caching for common phrases
hermes config set voice.tts.cache.enabled true
```

### Improve Accuracy

```bash
# Use larger model
hermes config set voice.stt.model large  # Slower, higher accuracy

# Reduce VAD sensitivity (less false triggers)
hermes config set voice.vad.sensitivity 0.3

# Increase phrase timeout (allow longer speech)
hermes config set voice.stt.phrase_timeout 5

# Enable language model context
hermes config set voice.stt.context.enabled true
```

### Optimize for Quality

```bash
# Use best TTS provider
hermes config set voice.tts.provider openai
hermes config set voice.tts.model tts-1-hd

# Highest quality TTS voice
hermes config set voice.tts.voice nova

# Better audio sample rate
hermes config set voice.tts.sample_rate 48000
```

### Balance Speed and Quality

```bash
# Medium model for balance
hermes config set voice.stt.model small

# Moderate speed
hermes config set voice.tts.speed 1.1

# Streaming for responsiveness
hermes config set voice.mode streaming
```

## Integration Examples

### Voice-Controlled Automation

```bash
# Create voice-activated cron job
hermes voice "Schedule a daily standup report at 9 AM"

# Voice command creates cron job
# Hermes confirms with voice response
```

### Voice + Messaging Gateway

```bash
# Enable voice in Telegram
hermes config set gateway.telegram.voice.enabled true

# Send voice message to Telegram bot
# Bot responds with voice message
```

### Voice in Delegation Workflow

```yaml
Parent uses voice to delegate:
- Speak delegation instructions
- Hermes transcribes and creates subagent task
- Subagent completes work
- Hermes reports results via voice
```

## Pitfalls

1. **API Costs**: Cloud STT/TTS providers charge per usage. Monitor usage and set limits. OpenAI Whisper API: $0.006/minute, TTS: ~$15/million chars.

2. **Microphone Quality**: Poor microphone quality degrades STT accuracy significantly. Use quality USB microphone or headset.

3. **Background Noise**: Noisy environments cause false triggers and poor accuracy. Use noise reduction or push-to-talk in noisy settings.

4. **Local Model Performance**: Local Whisper requires significant compute. Use tiny/base models on CPU, or GPU for larger models.

5. **Network Latency**: Cloud providers add network latency (500ms-2s). Use local models for real-time requirements.

6. **Language Detection**: Auto language detection can fail on short phrases. Set explicit language if primarily using one.

7. **Wake Word False Positives**: Similar-sounding phrases trigger wake word. Adjust sensitivity or use push-to-talk.

8. **Audio Device Conflicts**: Other apps using microphone cause conflicts. Close Zoom, Discord, etc. when using voice mode.

9. **TTS Speed**: Too fast sounds robotic, too slow is frustrating. Test and adjust for preference (0.9-1.2 recommended range).

10. **Interruption Issues**: Interruption feature can trigger on background sounds. Disable in noisy environments.

11. **Session Memory**: Voice sessions don't automatically maintain context. Enable conversation context in config.

12. **Privacy**: Voice data sent to cloud providers. Use local models for sensitive content.

## Verification Steps

1. Test audio devices:
```bash
hermes voice devices
# Verify microphone and speakers listed
```

2. Test STT:
```bash
hermes voice test-stt
# Speak test phrase
# Verify accurate transcription
```

3. Test TTS:
```bash
hermes voice test-tts "Hello, this is a test"
# Verify audio output
```

4. Test full voice interaction:
```bash
hermes voice
# Speak: "What is the weather today?"
# Verify response
```

5. Check latency:
```bash
hermes voice --debug
# Observe STT processing time
# Observe TTS synthesis time
# Total should be < 3-5 seconds for good UX
```

6. Verify configuration:
```bash
hermes config get voice
# Review all voice settings
```

## Troubleshooting

### No Audio Input

1. Check microphone connected: `hermes voice devices`
2. Test system audio: `arecord -l` (Linux) or `system_profiler SPAudioDataType` (macOS)
3. Check permissions: Grant microphone access
4. Verify device index: `hermes config set voice.input_device 0`
5. Test with other apps (Audacity, etc.)

### STT Not Working

1. Check provider configured: `hermes config get voice.stt.provider`
2. Verify API key set: `echo $OPENAI_API_KEY`
3. Test network connection to provider
4. Check logs: `hermes voice --debug`
5. Try different model: `hermes config set voice.stt.model whisper-1`
6. Verify audio format supported

### Poor Transcription Accuracy

1. Use larger model: `hermes config set voice.stt.model large`
2. Reduce background noise
3. Use better microphone
4. Speak clearly and slower
5. Set correct language: `hermes config set voice.stt.language en`
6. Increase phrase timeout: `hermes config set voice.stt.phrase_timeout 5`

### TTS Not Playing

1. Check speakers connected: `hermes voice devices`
2. Verify output device: `hermes config set voice.output_device 0`
3. Test system audio: Play test file
4. Check volume levels
5. Verify TTS provider: `hermes config get voice.tts.provider`
6. Check logs: `hermes voice --debug`

### High Latency

1. Use local models instead of cloud
2. Reduce model size: `hermes config set voice.stt.model tiny`
3. Enable streaming: `hermes config set voice.mode streaming`
4. Check network speed (for cloud providers)
5. Use faster device (GPU vs CPU)
6. Reduce buffer size: `hermes config set voice.stt.buffer_size 2048`

### Wake Word Not Triggering

1. Check enabled: `hermes config get voice.wake_word`
2. Adjust sensitivity: `hermes config set voice.wake_word.sensitivity 0.7`
3. Try different wake word
4. Reduce background noise
5. Speak wake word clearly
6. Check microphone working

### Voice Interruption Not Working

1. Check enabled: `hermes config get voice.interruption.enabled`
2. Adjust sensitivity: `hermes config set voice.interruption.sensitivity 0.7`
3. Speak louder when interrupting
4. Reduce background noise
5. Use push-to-talk as alternative

## Additional Resources

- Hermes voice documentation: https://hermes-agent.nousresearch.com/docs
- OpenAI Whisper: https://platform.openai.com/docs/guides/speech-to-text
- OpenAI TTS: https://platform.openai.com/docs/guides/text-to-speech
- Whisper (local): https://github.com/openai/whisper
- Faster-Whisper: https://github.com/guillaumekln/faster-whisper
- Piper TTS: https://github.com/rhasspy/piper
- Coqui TTS: https://github.com/coqui-ai/TTS