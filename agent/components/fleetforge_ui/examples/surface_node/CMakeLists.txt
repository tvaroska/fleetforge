cmake_minimum_required(VERSION 3.16)

set(PROJECT_VER "1.0.0")

list(APPEND EXTRA_COMPONENT_DIRS
    "${CMAKE_CURRENT_LIST_DIR}/../.."
    "${CMAKE_CURRENT_LIST_DIR}/../../../fleetforge")

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(fleetforge_surface_node)
