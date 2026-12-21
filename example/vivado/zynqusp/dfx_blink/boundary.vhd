library ieee, unisim, dfx_blink;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity boundary is
  port (
    led_static : out std_logic;
    led_module : out std_logic
    );
end boundary;

architecture arch of boundary is

  signal clock, slot_led : std_logic;
  signal counter : unsigned(24 downto 0) := (others => '0');

begin

  -- Internal oscillator, around 50 MHz
  startup: unisim.vcomponents.STARTUPE3
    port map(
      CFGMCLK => clock,
      DO => "0000",
      DTS => "0000",
      FCSBO => '1',
      FCSBTS => '0',
      GSR => '0',
      GTS => '0',
      KEYCLEARB => '1',
      PACK => '0',
      USRCCLKO => '0',
      USRCCLKTS => '0',
      USRDONEO => '1',
      USRDONETS => '1'
      );

  -- The component has no entity here, which leaves a black box
  slot: dfx_blink.slot.blinker
    port map(
      clock_i => clock,
      led_o => slot_led
      );

  -- The output of the slot is undefined while it is reconfigured. This
  -- is harmless for a LED: anything else needs to be isolated from it.
  regs: process(clock)
  begin
    if rising_edge(clock) then
      counter <= counter + 1;
      led_static <= counter(counter'left);
      led_module <= slot_led;
    end if;
  end process;

end arch;
