# NEMB (native energy measurement backend)

`libcodegreen-nemb`: providers (Intel/AMD RAPL, NVML, ROCm, IOReport), the sampler thread and ring buffer, marker
correlation and the C API (ABI 5, `nemb_abi_version()`, `nemb_version()`). Providers register through
`EnergyProvider::register_provider`; `third_party/nlohmann` (MIT) parses the config.

```bash
# From the repository root (the library is not a standalone CMake project)
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --target codegreen-nemb nemb-validation-test
ctest --test-dir build --output-on-failure
```

`tests/nemb_validation_test.cpp` drives the library with fake providers; no hardware is needed.
The Python reader of the output is `codegreen/instrumentation/language_runtimes/python/codegreen_runtime.py`.
