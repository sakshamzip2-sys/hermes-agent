---
name: bolna-sonal-agent
description: "Manage Sonal voice agent on Bolna. Field map for surgical config edits. Never load config.json into context — use tools for reads/writes."
version: 2.0.0
---

# Sonal Voice Agent — Config Field Map

Agent ID: `179ca15a-dd50-48cc-ba30-cdc668588791`
Config file: `/root/.hermes/skills/voice/bolna-sonal-agent/config.json` (source of truth, never read into context)

## Usage

- **Change a setting:** Call `update_voice_agent` with only the fields to change. Tool loads config.json internally, merges, pushes to Bolna, saves back.
- **Check a setting:** Call `get_voice_agent` with `fields` param listing what you need. Returns only those values.
- **Make a call:** Call `make_call` with phone number. Uses Sonal by default.
- **Full rebuild only:** Read config.json from disk. Avoid unless truly needed.

## Field Paths

`>` = nested key. All paths relative to root config object.

### Identity
| Field | Path | Type |
|-------|------|------|
| Name | `agent_name` | string |
| Welcome msg | `agent_welcome_message` | string, <15 words |
| Type | `agent_type` | other/inbound/outbound |

### Call Behavior — `tasks[0]>task_config`
| Field | Path suffix | Type | Notes |
|-------|-------------|------|-------|
| Max duration | `call_terminate` | seconds int | |
| Optimize latency | `optimize_latency` | bool | keep true |
| Welcome delay | `welcome_message_delay` | ms int | 0=instant |
| Hangup silence | `hangup_after_silence` | seconds int | |
| Hangup message | `call_hangup_message` | string | spoken at end |
| Incremental delay | `incremental_delay` | ms int | lower=faster |
| Backchanneling | `backchanneling` | bool | |
| Backchannel gap | `backchanneling_message_gap` | seconds int | |
| Backchannel start | `backchanneling_start_delay` | seconds int | |
| Interrupt words | `number_of_words_for_interruption` | int 1-5 | 1=most natural |
| Interrupt backoff | `interruption_backoff_period` | ms int | lower=faster |
| User online check | `check_if_user_online` | bool | |
| User online msg | `check_user_online_message` | string | |
| User online after | `trigger_user_online_message_after` | seconds int | |
| Voicemail detect | `voicemail` | bool | |
| VM check interval | `voicemail_check_interval` | float seconds | |
| VM detect time | `voicemail_detection_time` | float seconds | |
| VM detect duration | `voicemail_detection_duration` | float seconds | |
| VM min transcript | `voicemail_min_transcript_length` | int words | |
| VM message | `call_cancellation_prompt` | string | left on voicemail |
| Noise cancel | `noise_cancellation_level` | int 1-3 | MUST be int not string |
| Lang detect turns | `language_detection_turns` | int | |

### Telephony — `tasks[0]>tools_config`
| Field | Path suffix | Type | Notes |
|-------|-------------|------|-------|
| Input provider | `input>provider` | plivo/twilio | plivo for India |
| Output provider | `output>provider` | plivo/twilio | match input |
| Format | `input>format` | wav/mp3 | |

### LLM — `tasks[0]>tools_config>llm_agent>llm_config`
| Field | Path suffix | Type | Notes |
|-------|-------------|------|-------|
| Model | `model` | string | e.g. gpt-4.1-mini |
| Provider | `provider` | openai | |
| Temperature | `temperature` | float 0-1 | lower=focused |
| Max tokens | `max_tokens` | int | keep low for calls |
| Top P | `top_p` | float 0-1 | |
| Presence penalty | `presence_penalty` | float 0-2 | |
| Frequency penalty | `frequency_penalty` | float 0-2 | |

### TTS — `tasks[0]>tools_config>synthesizer`
| Field | Path suffix | Type | Notes |
|-------|-------------|------|-------|
| Provider | `provider` | elevenlabs/cartesia/sarvam | |
| Buffer size | `buffer_size` | int 50-250 | lower=faster |
| TTS model | `provider_config>model` | string | eleven_flash_v2_5=lowest latency |
| Voice name | `provider_config>voice` | string | |
| Voice ID | `provider_config>voice_id` | string | provider-specific UUID |
| TTS temp | `provider_config>temperature` | float 0-1 | |
| Similarity | `provider_config>similarity_boost` | float 0-1 | |
| Speed | `provider_config>speed` | float 0.5-2 | |
| Style | `provider_config>style` | float 0-1 | expressiveness |

### STT — `tasks[0]>tools_config>transcriber`
| Field | Path suffix | Type | Notes |
|-------|-------------|------|-------|
| Provider | `provider` | deepgram | |
| Model | `model` | nova-2 | |
| Language | `language` | hi/en | primary language |
| Endpointing | `endpointing` | ms int | lower=faster turn detect |
| VAD threshold | `vad_threshold` | float 0-1 | lower=more sensitive |
| VAD padding | `vad_prefix_padding_ms` | ms int | |
| Noise reduction | `noise_reduction` | bool | |
| Delay | `delay` | low/medium/high | |

### Multilingual — `tasks[0]>tools_config>multilingual_config`
| Field | Path suffix | Type |
|-------|-------------|------|
| Enabled | `enabled` | bool |
| Default lang | `active_language` | hi/en |
| Switch instructions | `switch_tool_description` | string |
| Per-lang prompt | `languages>{lang}>system_prompt` | string (shown in Canvas) |
| Per-lang handoff | `languages>{lang}>handoff_message` | string |
| Per-lang TTS | `languages>{lang}>synthesizer` | object |
| Per-lang STT | `languages>{lang}>transcriber` | object |

### Base Prompt — `agent_prompts>task_1>system_prompt`
Combined with per-language prompt at runtime. Edit via tool, not file.

## Gotchas
- `noise_cancellation_level` MUST be int, not string
- PUT API needs full config in `{"agent_config": {...}}` — tool handles this
- Per-language Canvas prompts supplement base prompt at runtime
- Cartesia voice IDs need UUID from their API, not string names
- `create_voice_agent` defaults: plivo, ElevenLabs Flash, Deepgram Nova-2, GPT-4.1-mini
