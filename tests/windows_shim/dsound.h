#pragma once

// The effect parameters from the Windows header, for building the effects natively in tests.
#include <cstdint>

using LONG = int32_t;
using DWORD = uint32_t;
using FLOAT = float;

struct DSFXGargle { DWORD dwRateHz, dwWaveShape; };
struct DSFXChorus { FLOAT fWetDryMix, fDepth, fFeedback, fFrequency; LONG lWaveform; FLOAT fDelay; LONG lPhase; };
struct DSFXFlanger { FLOAT fWetDryMix, fDepth, fFeedback, fFrequency; LONG lWaveform; FLOAT fDelay; LONG lPhase; };
struct DSFXEcho { FLOAT fWetDryMix, fFeedback, fLeftDelay, fRightDelay; LONG lPanDelay; };
struct DSFXDistortion { FLOAT fGain, fEdge, fPostEQCenterFrequency, fPostEQBandwidth, fPreLowpassCutoff; };
struct DSFXCompressor { FLOAT fGain, fAttack, fRelease, fThreshold, fRatio, fPredelay; };
struct DSFXParamEq { FLOAT fCenter, fBandwidth, fGain; };
struct DSFXWavesReverb { FLOAT fInGain, fReverbMix, fReverbTime, fHighFreqRTRatio; };
struct DSFXI3DL2Reverb {
    LONG lRoom, lRoomHF;
    FLOAT flRoomRolloffFactor, flDecayTime, flDecayHFRatio;
    LONG lReflections;
    FLOAT flReflectionsDelay;
    LONG lReverb;
    FLOAT flReverbDelay, flDiffusion, flDensity, flHFReference;
};

constexpr DWORD DSFXGARGLE_WAVE_TRIANGLE = 0;
constexpr DWORD DSFXGARGLE_WAVE_SQUARE = 1;
