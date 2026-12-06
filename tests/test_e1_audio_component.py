"""Independent acceptance tests for the managed PCM bands and optional scalar."""
import numpy as np
import pytest
from light_engine.analysis.audio import AudioAnalyzer
from light_engine.models import AudioFeatures, EffectContext
from light_engine.effects.scalar_source import ScalarSource

@pytest.mark.parametrize('sr',[22050,44100,48000])
@pytest.mark.parametrize('hz,band',[(60,0),(100,1),(200,2),(440,5),(880,7),(2000,10),(6000,14),(8500,15)])
def test_tone_amplitude_and_band(sr,hz,band):
    t=np.arange(round(sr*.05))/sr
    f=AudioAnalyzer(managed_spectrum=True).analyze(.05*np.sin(2*np.pi*hz*t),.05,sr)
    assert f.spectrum_valid[band]
    assert f.spectrum[band]==pytest.approx((20*np.log10(.05)+60)/60,abs=.015)
    assert f.spectrum[band]>=max(f.spectrum)-.005

@pytest.mark.parametrize('sr,n',[(8000,400),(44100,2),(44100,2205),(48000,2400)])
def test_silent_and_invalid_bands(sr,n):
    a=AudioAnalyzer(managed_spectrum=True)
    for samples in [np.zeros(n),np.sin(2*np.pi*1000*np.arange(n)/sr)*.05]:
        f=a.analyze(samples,.05,sr)
        assert all(np.isfinite(f.spectrum))
        assert all(0<=x<=1 for x in f.spectrum)
        assert all(v or x==0 for x,v in zip(f.spectrum,f.spectrum_valid))
        if n<=2: assert not any(f.spectrum_valid)
        if sr==8000: assert not any(f.spectrum_valid[14:])

def test_invalid_band_is_distinct_from_valid_zero():
    s=ScalarSource('audio.spectrum[15]')
    for v,x,expected in [(False,0,None),(False,.5,None),(True,0,0),(True,.5,.5)]:
        f=AudioFeatures(timestamp=0,spectrum=(x,)*16,spectrum_valid=(v,)*16)
        ctx=EffectContext(timestamp=0,delta_time=1/30,audio_features=f)
        assert s.sample_optional(ctx)==expected
        assert s.sample(ctx)==(expected or 0)

def test_pcm_legacy_contract_unchanged():
    sr=44100;t=np.arange(2205)/sr;x=.05*np.sin(2*np.pi*120*t)+.03*np.sin(2*np.pi*4500*t)
    a=AudioAnalyzer(managed_spectrum=False);b=AudioAnalyzer(managed_spectrum=True)
    for k in range(3):
        f=a.analyze(x,k*.025,sr);g=b.analyze(x,k*.025,sr)
        for field in ('pcm_rms','rms','bass','mid','treble','spectral_flux','onset','beat','silence'):
            assert getattr(f,field)==getattr(g,field)
