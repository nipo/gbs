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
  otherwise: the package holds databases of that version only. (Quartus
  can export version-compatible ones, gbs does not.)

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

On an SoC
---------

With ``HPS_INITIALIZATION "HPS FIRST"``, the boot image holds the I/O
of the HPS, the memory controller and the first stage boot loader
(``quartus-hps-periph-rbf``), and Linux loads the fabric
(``quartus-core-rbf``), then the partial bitstreams. The boot image only
changes with the settings of the HPS: other designs load on top of it.

Trusted Firmware-A on Agilex 5
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Partial reconfiguration from Linux needs a change in Trusted Firmware-A
(TF-A), which carries the bitstreams from Linux to the configuration
controller of the device. Without it, the partial bitstream loads and
Linux reports a success, but the first access of the HPS to the fabric
afterwards never completes, and the system hangs.

TF-A isolates the HPS from the fabric before any configuration, and only
connects it again after a full one. It must not isolate it for a partial
one, in ``intel_fpga_config_start()``:

.. code-block:: diff

    #if PLATFORM_MODEL == PLAT_SOCFPGA_AGILEX5
    	/*
    	 * To trigger isolation
    	 * FPGA configuration complete signal should be de-asserted
    	 */
   -	INFO("SOCFPGA: Request SDM to trigger isolation\n");
   -	status = mailbox_send_fpga_config_comp();
   +	if (!CONFIG_TEST_FLAG(flag, PARTIAL_CONFIG)) {
   +		INFO("SOCFPGA: Request SDM to trigger isolation\n");
   +		status = mailbox_send_fpga_config_comp();
    
   -	if (status < 0) {
   -		INFO("SOCFPGA: Isolation for FPGA configuration complete is not executed\n");
   +		if (status < 0) {
   +			INFO("SOCFPGA: Isolation for FPGA configuration complete is not executed\n");
   +		}
    	}
    #endif

The function is in ``socfpga_sip_svc.c``, whose folder depends on the
version:

- ``plat/intel/soc/common/`` in TF-A up to 2.16.0, and in the releases of
  Altera up to ``socfpga_v2.15.1``;
- ``plat/altera/soc/common_intel/`` in the development branch of TF-A.

None of these had the change on 2026-12-28. The Linux kernel needs none.
To tell whether a board is affected, look at its console during a partial
load: the firmware must not print ``Request SDM to trigger isolation``.
This message shows if TF-A is built with ``LOG_LEVEL`` 40 or more, as
debug builds are.
