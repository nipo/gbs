Vivado DFX (Partial Reconfiguration)
====================================

With Dynamic Function eXchange (DFX), parts of the FPGA are reconfigured while
the rest keeps running. gbs builds such designs in two steps:

1. A **platform** build, done once: the static design, with a reference module
   in each reconfigurable partition. It gives a full bitstream to boot from, and
   a platform package (``dfx-platform``) with what module builds need.
2. **Module** builds, done for every new module: one module for one partition,
   from the platform package and the sources of the module only. Each gives a
   partial bitstream to load at run time.

Both may be output groups of one project file, or of different ones: a module
build needs neither the sources nor the constraints of the static design.

.. code-block:: yaml

   root:
     - name: top
       deps:
         - mylib.shell          # instantiates the accel_rp component
       sources:
         - file_type: vhdl
           files: [top.vhd]

     - name: subtractor
       deps:
         - mylib.rm_subtractor
       sources:
         - file_type: dfx-platform
           files: [platform/platform.zip]

   output:
     - name: platform
       partition: top
       topcell: top
       target:
         part: xczu2eg-sfvc784-1-i
       dfx:
         partitions:
           accelerator:
             instance: shell/accel
             region:
               - SLICE_X38Y60:SLICE_X47Y119
               - DSP48E2_X3Y24:DSP48E2_X4Y47
             reference: mylib.rm_adder
       outputs:
         - {type: dfx-platform, path: platform/platform.zip}
         - {type: bitstream, path: full_adder.bit}
         - {type: partial-bitstream, path: adder_partial.bit}

     - name: subtractor
       partition: subtractor
       topcell: accel_rp
       target:
         part: xczu2eg-sfvc784-1-i
       dfx:
         partition: accelerator
       outputs:
         - {type: partial-bitstream, path: subtractor_partial.bit}

As in any project, an output of one group that is the source of another is
built first.

Platforms
---------

The ``dfx`` section of a platform has ``partitions``, which maps a name to each
reconfigurable partition:

- ``instance``: path of the reconfigurable cell below the topcell, as Vivado
  writes it (``shell/accel``)
- ``region``: site or clock region ranges reserved for the modules. They must
  hold the largest module, with every type of site it uses. Full clock region
  height is recommended.
- ``reference``: the gbs partition (``library.partition``) of the module the
  static design is implemented with. It is the module of the full bitstream.
- ``constraints`` (optional): extra XDC files for the synthesis of the
  reference module. Clocks do not belong here: gbs reads the clocks that reach
  the cell from the static design.

Outputs:

- ``dfx-platform``: the platform package, a zip file
- ``bitstream``: the full bitstream, with the reference modules
- ``partial-bitstream``: the partial bitstream of a reference module. With
  several partitions, ``dfx_partition`` tells which.
- the report and checkpoint types of the :doc:`vivado`

A reference module is required: the connections between the static design and
a partition are placed while implementing the static design, then frozen. A
real module there gets them placed for real logic, and gives the bitstream to
boot with.

Modules
-------

The ``dfx`` section of a module has ``partition``, the name of the partition of
the platform. The root partition of the group has the sources of the module,
and the platform package, of type ``dfx-platform``. The topcell is the entity
of the partition. XDC files of the root partition are read for the synthesis
of the module, out of context.

Outputs:

- ``partial-bitstream``
- ``bitstream`` (optional): a full bitstream with this module in place of the
  reference module, and other partitions left empty
- the report and checkpoint types of the :doc:`vivado`

Before Vivado gets to it, gbs checks that the module fits the platform, and
stops with a message saying what differs:

- the part of the group and that of the platform
- the partition name
- the topcell and the entity of the partition
- the Vivado version, as checkpoints only open in the version that wrote them
- the ports of the synthesized module and those of the partition

``pr_verify`` then compares the result with the platform implementation.

Writing the Design
------------------

Reconfigurable cells have to be black boxes in the static design:

1. Declare a component for each in a package, and instantiate the component. Do
   not use direct entity instantiation, which needs the entity.
2. Put this package in a gbs partition of its own, which the static design and
   the modules depend on.
3. Make one gbs partition per module. Each one defines an entity named after
   the component, with the same ports.
4. Keep the modules out of the dependencies of the root partition of the
   platform. gbs reports an error otherwise.

Use ``std_logic`` and ``std_logic_vector`` ports, and no generics: modules are
synthesized alone, and their ports must match those of the black box bit for
bit.

Signals leaving a cell are undefined while it is reconfigured, and the module
is in an unknown state afterwards. The static design has to isolate the cell
during that time, then reset it. gbs does not check this.

Build Steps
-----------

Platform:

1. The static design is synthesized with the cells as black boxes. The entity,
   ports and clocks of each cell are read from the result.
2. Each reference module is synthesized out of context, with its own sources
   only.
3. The static design is placed and routed with the reference modules, then
   stripped of them and locked.
4. Bitstreams are written, and the locked static design, the implementation
   with the reference modules and the interface of each partition are
   packaged.

Module:

1. The platform package is checked and unpacked.
2. The module is synthesized out of context.
3. It is placed and routed in the locked static design, the other partitions
   left empty.
4. ``pr_verify`` checks it against the platform implementation.
5. Bitstreams are written.

Each step has its own Vivado process and directory, so steps that do not depend
on each other run in parallel, up to ``max_parallel``. Set it according to the
available memory.

Constraint scripts that plugins generate for the design, such as the clock
domain crossing constraints of NSL, are applied to each module cell as well.

The locked static design is a checkpoint, which works on every device family
with DFX support. Abstract shells, which UltraScale+ and Versal devices allow,
are not used.

Matching Bitstreams
-------------------

A partial bitstream only fits the full bitstreams of the same static design.
Loading it over another one can break the running design. Bitstreams that go
together have the same ``USERID``, which is written in the header of ``.bit``
files, and in the manifest of the platform package:

.. code-block:: sh

   strings -n 8 full_adder.bit | head -1
   strings -n 8 subtractor_partial.bit | head -1
   unzip -p platform/platform.zip manifest.json

Limitations
-----------

gbs reports an error for:

- block designs, XCI files and packaged IPs (IPs created by a
  ``vivado-init-tcl`` script are fine in the static design)
- compressed outputs (``bitstream+gzip``)

Vivado running on a remote host is not supported.
