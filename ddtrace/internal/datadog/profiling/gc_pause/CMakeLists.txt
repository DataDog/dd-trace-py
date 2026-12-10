cmake_minimum_required(VERSION 3.19)

# setup.py passes the full file name of the extension, suffix included.
set(EXTENSION_NAME
    "_gc_pause.so"
    CACHE STRING "Name of the extension")
project(_gc_pause LANGUAGES CXX)
message(STATUS "Building extension: ${EXTENSION_NAME}")

list(APPEND CMAKE_MODULE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/../cmake")
include(AnalysisFunc)

find_package(Python3 COMPONENTS Interpreter Development)
if(NOT Python3_INCLUDE_DIRS)
    message(FATAL_ERROR "Python3_INCLUDE_DIRS not found")
endif()

add_library(${EXTENSION_NAME} SHARED _gc_pause.cpp gc_callbacks.cpp)
add_ddup_config(${EXTENSION_NAME})

# setup.py expects the exact file name, and only PyInit__gc_pause needs to be exported.
set_target_properties(
    ${EXTENSION_NAME}
    PROPERTIES PREFIX ""
               SUFFIX ""
               CXX_VISIBILITY_PRESET hidden
               VISIBILITY_INLINES_HIDDEN ON)

# include/ holds gc_callbacks.hpp for other extensions; remove_all lives in gc_callbacks.cpp (Py_BUILD_CORE / FT
# atomics). The profiling root provides dd_wrapper/include/clock.hpp, which is header-only: nothing links dd_wrapper.
target_include_directories(${EXTENSION_NAME} PRIVATE . include ..)
target_include_directories(${EXTENSION_NAME} SYSTEM PRIVATE ${Python3_INCLUDE_DIRS})

if(LIB_INSTALL_DIR)
    install(TARGETS ${EXTENSION_NAME} LIBRARY DESTINATION ${LIB_INSTALL_DIR})
endif()
