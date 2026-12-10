# NEMB (Native Energy Measurement Backend) - Cross-platform energy measurement library
cmake_minimum_required(VERSION 3.16)

set(NEMB_CORE_SOURCES
    src/nemb/core/energy_provider.cpp
    src/nemb/core/measurement_coordinator.cpp
)

find_package(JNI)
if(JNI_FOUND)
    message(STATUS "[ok] JNI found: ${JNI_INCLUDE_DIRS}")
endif()

set(NEMB_HAL_SOURCES
    src/nemb/hal/counter_manager.cpp
)

set(NEMB_UTILS_SOURCES
    src/nemb/utils/precision_timer.cpp
    src/nemb/utils/probe_aggregator.cpp
    src/nemb/utils/non_blocking_file_reader.cpp
    src/nemb/utils/session_registry.cpp
)

# Platform-conditional drivers: each platform only compiles its own providers
set(NEMB_DRIVERS_SOURCES
    src/nemb/drivers/nvidia_gpu_provider.cpp
)

if(WIN32)
    list(APPEND NEMB_DRIVERS_SOURCES
        src/nemb/drivers/windows_emi_provider.cpp
    )
elseif(APPLE)
    list(APPEND NEMB_DRIVERS_SOURCES
        src/nemb/drivers/darwin_ioreport_provider.cpp
        src/nemb/drivers/darwin_kpc_provider.cpp
    )
else()
    # Linux/POSIX: all RAPL + ARM providers
    list(APPEND NEMB_DRIVERS_SOURCES
        src/nemb/drivers/intel_rapl_provider.cpp
        src/nemb/drivers/amd_rapl_provider.cpp
        src/nemb/drivers/amd_gpu_provider.cpp
        src/nemb/drivers/arm_energy_provider.cpp
    )
endif()

set(NEMB_CONFIG_SOURCES
    src/nemb/config_loader.cpp
    src/nemb/codegreen_energy.cpp
)

set(NEMB_SOURCES
    ${NEMB_CORE_SOURCES}
    ${NEMB_HAL_SOURCES}
    ${NEMB_UTILS_SOURCES}
    ${NEMB_DRIVERS_SOURCES}
    ${NEMB_CONFIG_SOURCES}
)

add_library(codegreen-nemb SHARED ${NEMB_SOURCES})

# Export all symbols on Windows so ctypes can find C API functions.
# On Linux/macOS all symbols are exported by default; on MSVC nothing
# is exported unless marked with __declspec(dllexport) or this property.
set_target_properties(codegreen-nemb PROPERTIES WINDOWS_EXPORT_ALL_SYMBOLS ON)

target_include_directories(codegreen-nemb PUBLIC
    ${CMAKE_CURRENT_SOURCE_DIR}/include
    ${CMAKE_CURRENT_SOURCE_DIR}/src
)

if(JNI_FOUND)
    target_include_directories(codegreen-nemb PRIVATE ${JNI_INCLUDE_DIRS})
    target_compile_definitions(codegreen-nemb PRIVATE HAVE_JNI)
endif()

# nemb_version() returns "<pyproject.toml version>+<build id>"; the runtime refuses a library whose version differs and, in a
# source tree, one whose build id differs from the sources next to it (codegreen_runtime.nemb_source_build_id: the same
# digest). The build id is the first 12 hex digits of the SHA-256 of "<relative path>:<file SHA-256>\n" over the sorted
# include/ and src/ files; changing any of them re-runs the configure step.
if(NOT CODEGREEN_FULL_VERSION)
    message(FATAL_ERROR "CODEGREEN_FULL_VERSION is unset: configure from the repository root (cmake -S . -B build)")
endif()
file(GLOB_RECURSE _NEMB_HASHED CONFIGURE_DEPENDS RELATIVE ${CMAKE_CURRENT_SOURCE_DIR}
     include/*.hpp include/*.h src/*.cpp src/*.mm src/*.c)
list(SORT _NEMB_HASHED)
set(_NEMB_MANIFEST "")
foreach(_f IN LISTS _NEMB_HASHED)
    file(SHA256 ${CMAKE_CURRENT_SOURCE_DIR}/${_f} _digest)
    string(APPEND _NEMB_MANIFEST "${_f}:${_digest}\n")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/${_f})
endforeach()
string(SHA256 _NEMB_BUILD_ID "${_NEMB_MANIFEST}")
string(SUBSTRING "${_NEMB_BUILD_ID}" 0 12 NEMB_BUILD_ID)
set_source_files_properties(src/nemb/codegreen_energy.cpp PROPERTIES
    COMPILE_DEFINITIONS "CODEGREEN_VERSION=\"${CODEGREEN_FULL_VERSION}\";NEMB_BUILD_ID=\"${NEMB_BUILD_ID}\"")
target_compile_definitions(codegreen-nemb PRIVATE NEMB_EXPORTS)

# NVML is loaded at runtime via dlopen/LoadLibrary (no compile-time dependency).
# The NVIDIAGPUProvider always compiles and gracefully returns false if the
# NVIDIA driver is not installed on the target machine.

target_link_libraries(codegreen-nemb Threads::Threads)
if(NOT WIN32)
    target_link_libraries(codegreen-nemb dl m)
endif()

if(APPLE)
    find_library(CORE_FOUNDATION CoreFoundation REQUIRED)
    target_link_libraries(codegreen-nemb ${CORE_FOUNDATION} "-ldl")
    target_compile_definitions(codegreen-nemb PRIVATE CODEGREEN_DARWIN)
    set_target_properties(codegreen-nemb PROPERTIES
        SUFFIX ".dylib"
        INSTALL_RPATH "@loader_path"
    )
elseif(WIN32)
    target_link_libraries(codegreen-nemb pdh)
    target_compile_definitions(codegreen-nemb PRIVATE CODEGREEN_WINDOWS NOMINMAX)
endif()

install(TARGETS codegreen-nemb
    ARCHIVE DESTINATION lib
    LIBRARY DESTINATION lib
)

# Native validation tests (fake providers, no hardware): `ctest` builds the target through a fixture, then runs it.
add_executable(nemb-validation-test EXCLUDE_FROM_ALL tests/nemb_validation_test.cpp)
target_link_libraries(nemb-validation-test codegreen-nemb)
target_compile_definitions(nemb-validation-test PRIVATE CODEGREEN_VERSION="${CODEGREEN_FULL_VERSION}" NEMB_BUILD_ID="${NEMB_BUILD_ID}")
add_test(NAME nemb-validation-build COMMAND ${CMAKE_COMMAND} --build ${CMAKE_BINARY_DIR} --target nemb-validation-test)
add_test(NAME nemb-validation COMMAND nemb-validation-test)
set_tests_properties(nemb-validation-build PROPERTIES FIXTURES_SETUP nemb_validation_binary)
set_tests_properties(nemb-validation PROPERTIES FIXTURES_REQUIRED nemb_validation_binary)

# Probe aggregator test (controlled clock, constant-power series): compiles the aggregator sources itself.
add_executable(probe-aggregator-test EXCLUDE_FROM_ALL tests/probe_aggregator_test.cpp src/nemb/utils/probe_aggregator.cpp)
target_include_directories(probe-aggregator-test PRIVATE include)
find_package(Threads REQUIRED)
target_link_libraries(probe-aggregator-test Threads::Threads)
add_test(NAME probe-aggregator-build COMMAND ${CMAKE_COMMAND} --build ${CMAKE_BINARY_DIR} --target probe-aggregator-test)
add_test(NAME probe-aggregator COMMAND probe-aggregator-test)
set_tests_properties(probe-aggregator-build PROPERTIES FIXTURES_SETUP probe_aggregator_binary)
set_tests_properties(probe-aggregator PROPERTIES FIXTURES_REQUIRED probe_aggregator_binary)
