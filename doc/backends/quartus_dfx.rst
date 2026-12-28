Quartus partial reconfiguration
===============================

The Quartus backend builds designs with reconfigurable partitions from
the same project files as the Vivado one (see :doc:`vivado_dfx`): a
``dfx`` section in the root partition of the platform, ``dfx-platform``
packages, and module groups giving a ``partial-bitstream``. It needs
Quartus Prime Pro Edition.

.. code-block:: yaml

   root:
     - name: top
       deps: [demo.shell]
       sources:
         - {file_type: vhdl, files: [top.vhd]}
       dfx:
         partitions:
           slot:
             instance: shell/slot
             region: X10_Y20:X59_Y79
             reference: demo.rm_passthrough
     - name: subtractor
       deps: [demo.rm_subtractor]
       sources:
         - {file_type: dfx-platform, files: [build/platform.zip]}
   output:
     - name: platform
       partition: top
       topcell: top
       target: {part: A5EB013BB23BE4SCS}
       outputs:
         - {type: dfx-platform, path: build/platform.zip}
         - {type: bitstream, path: full.sof}
         - {type: partial-bitstream, path: passthrough.rbf}
     - name: subtractor
       partition: subtractor
       topcell: subtractor
       outputs:
         - {type: partial-bitstream, path: subtractor.rbf}

What differs from Vivado
------------------------

``region``
  Coordinates of the chip planner, ``X<left>_Y<bottom>:X<right>_Y<top>``,
  one or several. The placement region is reserved, and for core logic
  only. The routing region is one unit larger on each side: those of two
  partitions must not overlap, so leave room between them.

``instance``
  Below the topcell, with slashes. It may be left out when a plugin
  generating the partition told its entity: gbs then synthesizes the
  design twice, the first time to find the instance.

``constraints``
  SDC files of the reference module. The package holds them and those of
  the static design: a module build reads them all again, except those of
  the reference module it replaces, since a partition database does not
  keep the clocks of the top.

``topcell`` of a module group
  The entity to put in the partition. It may be left out when a plugin
  generating the partition told its entity.

Module sources
  VHDL, Verilog and SDC. Modules hold core logic only.

Quartus version
  A module build needs the version the platform was built with, and stops
  otherwise: partition databases do not move between versions.

How it works
------------

The platform is a base revision (``PR_BASE``), with the reference modules
in the partitions. Once fitted, its static region and its reference
modules are exported to partition databases, which go in the package. A
module is an implementation revision (``PR_IMPL``) of that static region:
its entity is bound to the partition, and the other partitions keep their
reference modules.

gbs does not compare the ports of a module with those of the partition:
that is left to Quartus.

The device refuses a partial bitstream made for another static region.
gbs sets no user ID in the bitstream: the platform ID register of the
partitions NSL generates reads as its ``simulation_id_c`` generic, 0 by
default.
